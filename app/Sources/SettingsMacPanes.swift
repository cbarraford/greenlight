import AppKit
import SwiftUI

/// Local edit buffer for assistant-name text fields (`AssistantNameField` in Settings and `ChatNameField` in Chat).
/// Lets the user clear the field or type spaces while keeping `AppSettings.name` normalized and non-empty,
/// and reconciles external renames from other windows so a stale draft never overwrites a newer name.
final class AssistantNameDraft: ObservableObject {
    @Published var text: String
    private var lastSyncedName: String
    private var appliedText: String

    init(_ initialName: String) {
        let clean = AppSettings.normalizedAssistantName(initialName)
        self.text = clean
        self.lastSyncedName = clean
        self.appliedText = clean
    }

    /// Called when the text field's `text` changes. Ignores programmatic sync writes.
    func handleTextChange(_ newText: String, updateName: (String) -> Void) {
        guard newText != appliedText else { return }
        appliedText = newText
        let clean = AppSettings.normalizedAssistantName(newText)
        lastSyncedName = clean
        updateName(clean)
    }

    /// Called when the shared `name` binding changes. Accepts external renames (even while focused)
    /// while ignoring echoes of our own live writes so cleared text or trailing spaces stay intact.
    func handleExternalNameChange(_ newName: String) {
        let clean = AppSettings.normalizedAssistantName(newName)
        guard clean != lastSyncedName else { return }
        lastSyncedName = clean
        appliedText = clean
        if text != clean { text = clean }
    }

    /// Commits on Return, focus loss, or view disappearance. Never overwrites a newer external `name`
    /// when this field has no unapplied local keystroke; snaps cleared/whitespace drafts back to `"Greenlight"`.
    func commit(currentName: String, updateName: (String) -> Void) {
        let cleanCurrent = AppSettings.normalizedAssistantName(currentName)
        let target = text != appliedText ? AppSettings.normalizedAssistantName(text) : cleanCurrent
        lastSyncedName = target
        appliedText = target
        if target != cleanCurrent { updateName(target) }
        if text != target { text = target }
    }
}

/// Settings › General › Assistant name: keeps a local draft while typing (so clearing the field or typing spaces works)
/// while ensuring `AppSettings.name` and persisted preferences fall back to `"Greenlight"` instead of storing `""`.
struct AssistantNameField: View {
    @Binding var name: String
    let look: Int
    @StateObject private var draft: AssistantNameDraft  // not @State: see Config.swift
    @FocusState private var focused: Bool

    init(name: Binding<String>, look: Int) {
        self._name = name
        self.look = look
        self._draft = StateObject(wrappedValue: AssistantNameDraft(name.wrappedValue))
    }

    private func commit() {
        draft.commit(currentName: name) { if name != $0 { name = $0 } }
    }

    var body: some View {
        let _ = look  // DSField snapshots isDark/accentSet on init; re-ink on live theme/appearance flips
        TextField(AppSettings.defaultAssistantName, text: $draft.text)
            .textFieldStyle(DSField())
            .frame(width: 208)
            .focused($focused)
            .accessibilityLabel("Assistant name")
            .onAppear { draft.handleExternalNameChange(name) }
            .onSubmit(commit)
            .onChange(of: draft.text) { _, val in
                draft.handleTextChange(val) { if name != $0 { name = $0 } }
            }
            .onChange(of: focused) { _, isFocused in
                if !isFocused { commit() }
            }
            .onChange(of: name) { _, newName in
                draft.handleExternalNameChange(newName)
            }
            .onDisappear(perform: commit)
    }
}

extension SettingsView {
    // MARK: This Mac

    @ViewBuilder var general: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            sectionHeader("Open on launch")
            HStack(alignment: .top, spacing: DS.Space.s16) {
                ForEach(Floors.levels.filter { $0.0 != "runway" }, id: \.0) { floor in
                    let description = floor.0 == "greenlight" ? "Dashboard and chat" : floor.0 == "basement" ? "Terminal with sidebar" : "Terminal only"
                    SettingsChoice(title: floor.1, subtitle: description, selected: c.termOpens == floor.0, floor: floor.0, dark: isDark) {
                        c.termOpens = floor.0
                    }
                }
            }
            HStack(spacing: DS.Space.s4) {
                keycaps("⌘N")
                note("always opens a new window in Pipe.")
            }.frame(maxWidth: .infinity)
        }
        box("Menu bar and Dock") {
            row("Menu bar click", c.menuClick == "glance" ? "Show quick actions and items that need you. Right-click for the menu."
                                                          : "Show or hide Greenlight. Right-click for Glance.") {
                Picker("Menu bar click", selection: $c.menuClick) { Text("Glance").tag("glance"); Text("Window").tag("window") }
                    .labelsHidden().pickerStyle(.segmented).fixedSize()
            }
            row("Dock icon", "Debug uses a gray center.") {
                HStack(spacing: DS.Space.s16) { ForEach(["Default", "Debug"], id: \.self) { dockTile($0) } }
            }
        }
        box("Editor") {
            SettingsEditorsLoader(peek: actions.peekEditors) { editors, loaded in
                let hint = loaded && editors.isEmpty
                    ? "Install Zed, Cursor or VS Code to open files and workspaces from Greenlight."
                    : "For file links and every Open in… button, on remote hosts too. Automatic uses the first installed of Zed, Cursor and VS Code."
                row("Open files and workspaces in", hint) {
                    Picker("Editor", selection: Binding(get: { editors.contains { $0.bid == c.editor } ? c.editor : "" }, set: { c.editor = $0; actions.tick() })) {
                        Text("Automatic").tag("")
                        ForEach(editors, id: \.bid) { Text($0.name).tag($0.bid) }
                    }.labelsHidden().fixedSize().disabled(editors.isEmpty)
                }
            }
        }
        box("Chat") {
            row("Assistant name", "The name shown in chat and voice mode.") {
                AssistantNameField(name: $c.name, look: settings.look)
            }
            row("Show or hide the assistant", "Works from any app.") { keycaps("⌃⌥M") }
        }
        box("When Greenlight hits a new error", aside: "Reports are public issues on github.com/cbarraford/greenlight") {
            Picker("When Greenlight hits a new error", selection: Binding(get: { c.bugReports }, set: { c.bugReports = $0; actions.bugModeChanged() })) {
                bugChoice("manual", "Manual only", "Never ask and never send. You can still report a bug yourself.")
                bugChoice("ask", "Ask when there's a new error", "See the exact report first, then file it or skip it.")
                bugChoice("auto", "File new errors automatically", "Opens a public issue from your GitHub account for each new error, without asking, up to three a day. Only the error's type, its place in the code, and version numbers. Never attachments or logs.")
            }.pickerStyle(.radioGroup).labelsHidden().padding([.horizontal, .top], DS.Space.s16).padding(.bottom, DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading)
        }
        box("Bug reports", aside: "Files through gh on \(hostLabel). Without it, GitHub's form opens in your browser.") {
            row("Report something yourself", "Also in the footer, and under Help.") {
                Button("Report a bug…") { actions.reportBug() }
            }
        }
        box {
            linkRow("Keyboard shortcuts", "View all") { c.settingsTab = "Keyboard" }
        }
    }

    /// One option of a radio group whose description says what it does before you pick it (issue 777).
    func bugChoice(_ id: String, _ title: String, _ hint: String) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) { Text(title).font(ds(DS.TypeRole.body)).foregroundColor(fg); note(hint) }
            .padding(.bottom, DS.Space.s8).tag(id)
    }

    func dockTile(_ id: String) -> some View {
        let on = c.dockIcon == id
        return Button { c.dockIcon = id } label: {
            VStack(spacing: DS.Space.s4) {
                Image(nsImage: Bundle.main.image(forResource: id == "Debug" ? "GreenlightDebug" : "Greenlight") ?? NSApp.applicationIconImage)
                    .resizable().frame(width: DS.Space.s48, height: DS.Space.s48)
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(on ? Color(accentSet.ring, dark: isDark) : Color.clear, lineWidth: 2))
                Text(id).font(ds(on ? DS.TypeRole.labelSm : DS.TypeRole.caption)).foregroundColor(on ? fg : sub)
            }.contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel("\(id) Dock icon").accessibilityAddTraits(on ? .isSelected : [])
    }

    var resetAppearanceButton: some View {
        Button {
            c.restyle {
                darkTheme = named("", "Greenlight")
                lightTheme = named("", "GitHub Light")
                accentName = "signal"
                themeName = DSPalette.themes[0].id
                customColors = [:]
                chatFont = "System"
                codeFont = "SF Mono"
                fontSize = 13
                ud.set("auto", forKey: "appearance")
            }
            if c.voice.look.id != "default" { c.voice.look = lookNamed("default") }
            rs.appearanceDetail = nil
            actions.tick()
        } label: {
            Label { Text("Reset appearance") } icon: { Image(ds: "undo", size: iconSize(DS.TypeRole.label.size)) }
                .font(ds(DS.TypeRole.label)).foregroundColor(sub)
        }.buttonStyle(.plain).help("Restore the theme, accent, text, chat look, fonts and terminal themes")
            .background(UITestTag(id: "resetAppearance"))
    }

    @ViewBuilder var appearance: some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                HStack {
                    sectionHeader("Appearance")
                    Spacer()
                    note(appearanceMode == "auto" ? "Follows macOS" : appearanceMode == "dark" ? "Dark in every window" : "Light in every window")
                }
                HStack(spacing: DS.Space.s16) {
                    ForEach(App.appearances, id: \.0) { key, name in
                        SettingsChoice(title: name, selected: appearanceMode == key, floor: "greenlight", dark: key == "auto" ? nil : key == "dark") {
                            c.restyle { ud.set(key, forKey: "appearance") }
                            actions.tick()
                        }
                    }
                }
            }
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                HStack {
                    sectionHeader("Theme")
                    Spacer()
                    note(customColors.isEmpty ? themeSet.name : "\(themeSet.name) with your colours")
                }
                HStack(spacing: DS.Space.s16) {
                    ForEach(DSPalette.themes, id: \.id) { t in
                        SettingsChoice(title: t.name, selected: t.id == themeName, floor: "greenlight", dark: isDark, theme: t) {
                            c.restyle { themeName = t.id }
                        }
                    }
                }
            }
            box {
                appearanceDisclosure(.colors, "Advanced colours", customColors.isEmpty ? "The theme's own" : "Custom") { customColorRows }
                row("Accent color", "Used for buttons, links and focus.") {
                    HStack(spacing: DS.Space.s4) { ForEach(accents, id: \.id) { AccentDot(c: c, a: $0) } }
                }
                row("Contrast", "Follows macOS accessibility settings.") {
                    Image(ds: "lock", size: iconSize(DS.TypeRole.label.size)).foregroundColor(sub).accessibilityHidden(true)
                    Text(NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast ? "Increased" : "Standard").font(ds(DS.TypeRole.label)).foregroundColor(sub)
                }
            }
        }
        textAndChat
        box("Terminal and dashboard") {
            appearanceDisclosure(.themes, "Terminal theme", theme.name) {
                row("In light mode") { termTheme(dark: false) }
                row("In dark mode") { termTheme(dark: true) }
            }
            appearanceDisclosure(.dashboard, "Dashboard", customDashboard ? "Custom" : "Built-in") { dashboardRows }
        }
    }

    var textAndChat: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack {
                sectionHeader("Text and chat")
                Spacer()
                Button { rs.showChatPreview.toggle() } label: {
                    Label { Text(rs.showChatPreview ? "Hide preview" : "Show preview") } icon: { Image(ds: "window", size: iconSize(DS.TypeRole.label.size)) }
                        .font(ds(DS.TypeRole.label)).foregroundColor(sub)
                }.buttonStyle(.plain)
            }
            box {
                row("Text size", "Chat, settings and terminal.") {
                    Text("A").font(ds(DS.TypeRole.caption)).foregroundColor(sub).accessibilityHidden(true)
                    Slider(value: Binding(get: { fontSize }, set: { v in c.restyle { fontSize = v } }), in: textSizes, step: 1)
                        .frame(width: 144).accessibilityLabel("Text size")
                    Text("A").font(ds(DS.TypeRole.title)).foregroundColor(sub).accessibilityHidden(true)
                    Text("\(Int(fontSize)) pt").font(ds(DS.TypeRole.label).monospacedDigit()).foregroundColor(sub).fixedSize().frame(minWidth: 36, alignment: .trailing)
                }
                row("Chat look", c.voice.look.id == "default" ? "Follows the window appearance." : "Green text on a dark background.") {
                    Picker("Chat look", selection: Binding(get: { c.voice.look.id }, set: { c.voice.look = lookNamed($0) })) {
                        Text("Default").tag("default"); Text("Phosphor").tag("phosphor")
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
                appearanceDisclosure(.fonts, "Fonts", "\(chatFont) · \(codeFont)") {
                    row("Chat font", "Messages, the composer and questions.") { fontPicker("Chat font", chatFont) { chatFont = $0 } }
                    row("Code font", "Code blocks, logs and the terminal.") { fontPicker("Code font", codeFont) { codeFont = $0 } }
                }
            }
            if rs.showChatPreview { SettingsChatPreview(look: c.look) }
        }
    }

    @ViewBuilder private func appearanceDisclosure<V: View>(_ section: RulesStore.AppearanceDetail, _ title: String, _ value: String,
                                                            @ViewBuilder content: () -> V) -> some View {
        let expanded = rs.appearanceDetail == section
        linkRow(title, value, expanded: expanded) { rs.appearanceDetail = expanded ? nil : section }
        if expanded { dependent(off: false, content) }
    }

    /// Advanced colours (§2.6): each key colour in light and in dark, over the theme. A dot marks one you've set.
    @ViewBuilder private var customColorRows: some View {
        row("", "Pick a colour to replace the theme's own. Everything else follows it.") {
            Text("Light").font(ds(DS.TypeRole.caption)).foregroundColor(sub).frame(width: 44)
            Text("Dark").font(ds(DS.TypeRole.caption)).foregroundColor(sub).frame(width: 44)
        }
        ForEach(customColorKeys, id: \.id) { k in
            row(k.name) {
                CustomColorWell(c: c, key: k.id, name: k.name, dark: false).frame(width: 44)
                CustomColorWell(c: c, key: k.id, name: k.name, dark: true).frame(width: 44)
            }
        }
        if let warn = customContrastWarningText() { row("", warn) { EmptyView() } }
        row("") {
            Button("Use the theme's colours") { c.restyle { customColors = [:] } }.disabled(customColors.isEmpty)
                .background(UITestTag(id: "resetCustomColors"))
        }
    }

    private var customDashboard: Bool { c.customPage || !c.fluidURL.isEmpty }

    @ViewBuilder private var dashboardRows: some View {
        row("Source", customDashboard ? "Your own page on the left of the window." : "The live workspace dashboard.") {
            Picker("Source", selection: Binding(get: { customDashboard }, set: { v in
                c.customPage = v
                if !v && !c.fluidURL.isEmpty { c.fluidURL = ""; c.reloadFluid() }
            })) { Text("Built-in").tag(false); Text("Custom").tag(true) }.labelsHidden().pickerStyle(.segmented).fixedSize()
        }
        if customDashboard {
            row("Location", "A file on this Mac or an http(s) URL. Return reloads it.") {
                TextField("File on this Mac or http(s) URL", text: $c.fluidURL).textFieldStyle(DSField()).onSubmit(c.reloadFluid).frame(width: 240)
                Button("Reload", action: c.reloadFluid)
            }
        }
    }

    /// The terminal canvas's theme in one appearance (§2.5): a swatch of it and the theme menu.
    func termTheme(dark: Bool) -> some View {
        let t = dark ? darkTheme : lightTheme
        return HStack(spacing: DS.Space.s8) {
            Text("ab").font(ds(DS.TypeRole.code, mono: true)).foregroundColor(Color(nsColor: t.fg)).frame(width: 32, height: 22)
                .background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(Color(nsColor: t.bg))).overlay(RoundedRectangle(cornerRadius: DS.Radius.xs).stroke(edge)).accessibilityHidden(true)
            Picker(dark ? "Dark terminal theme" : "Light terminal theme", selection: Binding(get: { t.name }, set: { n in
                c.restyle { if let t = themes.first(where: { $0.name == n }) { if dark { darkTheme = t } else { lightTheme = t } } }
            })) { ForEach(themes.filter { $0.dark == dark }, id: \.name) { Text($0.name).tag($0.name) } }.labelsHidden().fixedSize()
        }
    }

    func fontPicker(_ label: String, _ current: String, _ set: @escaping (String) -> Void) -> some View {
        Picker(label, selection: Binding(get: { current }, set: { v in c.restyle { set(v) } })) {
            ForEach(fontChoices, id: \.self) { Text($0).tag($0) }
        }.labelsHidden().fixedSize()
    }

    /// Settings ▸ Speaking voice's note for the voice picked.
    static func speakingHint(for kind: String, assistant: String) -> String {
        switch kind {
        case "live": return "OpenAI's GPT-Live 1.2 holds the conversation: it hears you, hands each request to \(assistant) and reads its answer. About $0.05 a minute while voice mode is on; if it fails, voice mode stops and says why (no Apple voice standing in)."
        case "gemini": return "Google's Gemini 4 Live (preview) holds the conversation: it hears you, hands each request to \(assistant) and reads its answer. It only speaks answers to what you say: replies to typed messages, check-ins and voice mode's own notes stay on screen. Google lists about $0.005 a minute listening and $0.02 speaking, plus each turn re-reads the conversation so far; on Google's free tier what you say may be used to improve its products. If it fails, voice mode stops and says why."
        default: return "Kokoro runs on this Mac. ElevenLabs is paid and is sent each line. Either falls back to Apple's voice."
        }
    }
    var speakingHint: String { Self.speakingHint(for: Speech.shared.kind, assistant: c.name) }
    @ViewBuilder var chat: some View {
        box {
            ruled(ModelSelector(c: c, title: "Chat model", hint: "Changes apply from your next message.", model: $c.model, effort: $c.effort, fallbacks: $c.modelFallbacks, tier: .capable))
            toggleRow("Live activity", "Under the reply as \(c.name) works: the running tool call, time, tokens and speed, like Claude Code.", $c.liveLine)
            toggleRow("Verbose activity", "A live log above the message box: \(c.name)'s every command with its output, what your agents are doing, and each move Greenlight makes.", $c.verbose)
        }
        ScopedObserver(AudioDevices.shared) { audio in
            box("Microphone & speakers") {
                devicePicker("Microphone", .input, "What dictation and voice mode hear.", audio: audio)
                devicePicker("Speakers", .output, "Where voice mode and voice previews play.", audio: audio)
            }
        }
        let status = engineStatus  // "Ready · …" or "Not ready · …": the hint says it, no dot
        box("Dictation") {
            row("Engine", status) {
                Picker("Voice engine", selection: $c.engine) { ForEach(engines, id: \.0) { Text($0.1).tag($0.0) } }.labelsHidden().fixedSize()
            }
            if c.engine == "whisper" { dependent(off: false) { row("Whisper model") { Button("Choose model…") { actions.pickModel() } } } }
            if c.engine == "openai" { dependent(off: false) { row("OpenAI key", openAIKeySource()) { Button("Set key…") { actions.setKey() } } } }
            row("Shortcut", "Press it in any app to dictate to the chat.") { shortcutEditor }
        }
        box("Voice mode") {
            row("Speaking voice", Speech.shared.status.isEmpty ? speakingHint : Speech.shared.status) {
                Picker("Speaking voice", selection: Binding(get: { Speech.shared.kind }, set: { ud.set($0, forKey: "speech"); LivePreview.existing?.stop(); Speech.shared.stop(); Speech.shared.warm(); c.voiceTest = ""; c.objectWillChange.send() })) {
                    ForEach(Speech.kinds, id: \.0) { Text($0.1).tag($0.0) }
                }.labelsHidden().fixedSize().background(UITestTag(id: "speakingVoicePicker"))
            }
            if Speech.shared.kind == "kokoro" { dependent(off: false) { row("Kokoro voice", "a = American, b = British; f/m = female/male.") {
                Picker("Kokoro voice", selection: Binding(get: { Speech.shared.kokoroVoice }, set: { ud.set($0, forKey: "kokoroVoice"); c.objectWillChange.send() })) {
                    ForEach(Speech.kokoroVoices, id: \.self) { Text($0).tag($0) }
                }.labelsHidden().fixedSize()
            } } }
            if let api = LiveAPI.of(Speech.shared.kind) { dependent(off: false) {
                if api.kind == "live" { row("OpenAI key", openAIKeySource() + " The same key as the OpenAI Whisper engine.") { Button("Set key…") { actions.setKey() } } }
                else { row("Gemini key", geminiKeySource()) { Button("Set key…") { actions.askKey("gemini", "Gemini API key", "Gemini Live voice mode") } } }
                ScopedObserver(LivePreview.shared) { preview in
                    row("\(api.name) voice", preview.hint ?? "Picking one says “\(livePreviewLine)” in it. Fixed for each session: a new one takes effect next time voice mode starts.") {
                        if case .loading = preview.phase { ProgressView().controlSize(.small).accessibilityLabel("Getting the voice") }
                        Button { preview.busy ? preview.stop() : preview.play(api.voice, voiceOn: c.voice.on, api: api) } label: {
                            Image(ds: preview.busy ? "stop" : "play").frame(width: 14)
                        }.help(preview.busy ? "Stop the preview" : "Hear this voice").accessibilityLabel(preview.busy ? "Stop the preview" : "Hear this voice")
                        Picker("\(api.name) voice", selection: Binding(get: { api.voice }, set: {
                            guard $0 != api.voice else { return }
                            ud.set($0, forKey: api.voiceKey); c.voiceTest = ""; c.objectWillChange.send()
                            preview.play($0, voiceOn: c.voice.on, api: api)
                        })) {
                            ForEach(api.voices, id: \.self) { Text($0.capitalized).tag($0) }
                        }.labelsHidden().fixedSize()
                    }
                }
            } }
            if Speech.shared.kind == "eleven" { dependent(off: false) {
                row("ElevenLabs key", keychain("elevenlabs")?.isEmpty == false ? "Stored in your Keychain." : "No key: set one here.") { Button("Set key…") { actions.askKey("elevenlabs", "ElevenLabs API key", "voice mode's speaking voice") } }
                row("ElevenLabs voice ID", "From elevenlabs.io → Voices. Empty: Sarah.") {
                    TextField("EXAVITQu4vr4xnSDxMaL", text: Binding(get: { ud.string(forKey: "elevenVoice") ?? "" }, set: { ud.set($0.trimmingCharacters(in: .whitespaces), forKey: "elevenVoice"); Speech.shared.warm() })).frame(width: 216)
                }
            } }
            if Speech.shared.kind != "apple" && LiveAPI.of(Speech.shared.kind) == nil { dependent(off: false) {
                row("Test the voice", c.voiceTest.isEmpty ? "Says one line now, in this voice, and shows why if it can't." : c.voiceTest) {
                    Button("Test") {
                        let name = Speech.kinds.first { $0.0 == Speech.shared.kind }?.1 ?? "this voice"
                        c.voiceTest = "Asking \(name)…"
                        Speech.shared.test("Hi, this is how \(c.name) sounds.") { why in c.voiceTest = why.map { "Failed: \($0)" } ?? "Played by \(name). Voice mode will use it." }
                    }
                }
            } }
            row("Thinking motion", "While \(c.name) works, the thinking visual below plays on the stage and gives way as the answer arrives. Off: the stage stays still. Reduce Motion keeps it still either way.") {
                Toggle("Thinking motion", isOn: Binding(get: { c.voice.thinkingMotion }, set: { c.voice.thinkingMotion = $0; c.objectWillChange.send() })).labelsHidden().toggleStyle(.switch)
            }
            dependent(off: !c.voice.thinkingMotion) {
                row("Thinking visual", "What the stage draws while \(c.name) works.") {
                    ForEach(ThinkingVisual.allCases, id: \.self) { VisualTile(c: c, v: $0) }
                }
            }
            row("Echo cancellation", "Keeps \(c.name)'s voice out of the mic. Off for a screen recording: with it on, macOS can turn your mic down in other apps and leave \(c.name)'s voice out of the recording. Applies when voice mode next starts.") {
                // a new engine: the old one's output is still wired for voice processing
                Toggle("Echo cancellation", isOn: Binding(get: { c.voice.echoCancel }, set: { ud.set($0, forKey: "voiceEcho"); c.voice.staleEngine = true; c.objectWillChange.send() })).labelsHidden().toggleStyle(.switch)
            }
            dependent(off: !c.voice.echoCancel) {
                row("Interrupt by talking", "Talk over \(c.name) to cut it off. Off: it finishes each answer first (for speakers that echo).") {
                    Toggle("Interrupt by talking", isOn: Binding(get: { c.voice.bargeIn }, set: { ud.set($0, forKey: "voiceBargeIn"); c.objectWillChange.send() })).labelsHidden().toggleStyle(.switch)
                }
            }
            row("Speak daily briefs", "When voice mode is on, speak the morning brief and end-of-day handoff on the voice stage.") {
                Toggle("Speak daily briefs", isOn: $c.speakBriefs).labelsHidden().toggleStyle(.switch)
            }
        }
        HStack(spacing: DS.Space.s4) {
            note("Standing instructions for Greenlight have their own page:")
            Button("Instructions") { c.settingsTab = "Instructions" }.buttonStyle(.link).font(sys(size: DS.TypeRole.label.size))
        }.padding(.horizontal, 10)
    }

    /// A device picker: System default, the connected devices, and a pick that's unplugged (kept, named, not connected). Saved at once;
    /// dictation uses it from its next recording, voice mode from its next start.
    func devicePicker(_ label: String, _ p: AudioPick, _ hint: String, audio: AudioDevices) -> some View {
        let list = audio.currentList(p), uid = p.uid, loaded = audio.loaded
        let route = loaded ? audioRoute(uid, list) : (uid.isEmpty ? .system : .picked)
        return row(label, Self.pickHint(p, list, hint, voiceOn: c.voice.on, loaded: loaded)) {
            if route == .missing {  // the state in a shape too, not only the words (§13)
                Image(ds: "alert", size: iconSize(DS.TypeRole.body.size)).foregroundColor(dim).help("Not connected").accessibilityLabel("Not connected")
            }
            Picker(label, selection: Binding(get: { p.uid }, set: { u in
                guard u != p.uid else { return }
                p.set(list.first { $0.uid == u }); c.objectWillChange.send()  // redraws the picker; engines read the pick as they start
            })) {
                Text("System default").tag("")
                if !loaded, !uid.isEmpty { Text(Self.pickName(p.name.isEmpty ? uid : p.name)).tag(uid) }
                if route == .missing { Text("\(Self.pickName(p.name, max: 20)) (not connected)").tag(uid) }  // the suffix counts toward the width too
                ForEach(list, id: \.uid) { Text(Self.pickName($0.name)).tag($0.uid) }
            }.labelsHidden().fixedSize().disabled(!loaded)
        }
    }

    /// A name in its picker, at most `max` characters. A pop-up is as wide as its longest item, so one long name (even an
    /// unpicked one) would push the row, and the window, past its edge. For a device the end goes: makers put the model up front
    /// ("Jabra Evolve2 65 …"). `middle` keeps both ends instead, for names told apart at the end ("Customer services — EU" / "— US").
    // ponytail: characters, not points; a name of wide glyphs (CJK, emoji) can still run past the row at Settings' 820pt minimum. Measure with the
    // control's NSFont if that turns up.
    static func pickName(_ s: String, max: Int = 28, middle: Bool = false) -> String {
        guard s.count > max else { return s }
        return middle ? s.prefix(max / 2) + "…" + s.suffix(max - 1 - max / 2) : s.prefix(max - 1) + "…"
    }

    /// Shortens `s` to fit `maxWidth` points in the control's system font, so wide glyphs (uppercase, CJK, emoji) never push a
    /// pop-up past its column (#372). `middle: true` keeps both ends so long model/project names sharing a prefix stay distinct.
    static func pickName(_ s: String, maxWidth: CGFloat, middle: Bool = false) -> String {
        let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: NSFont.systemFontSize)]
        let width: (String) -> CGFloat = { ($0 as NSString).size(withAttributes: attrs).width }
        guard width(s) > maxWidth, s.count > 2 else { return s }
        let chars = Array(s)
        var lo = 1, hi = chars.count - 1
        func cut(_ n: Int) -> String {
            if !middle { return String(chars.prefix(n)) + "…" }
            let left = (n + 1) / 2, right = n - left
            return String(chars.prefix(left)) + "…" + String(chars.suffix(right))
        }
        while lo < hi {
            let mid = (lo + hi + 1) / 2
            if width(cut(mid)) <= maxWidth { lo = mid } else { hi = mid - 1 }
        }
        return cut(lo)
    }

    /// Under a device picker: what it's for, and when the pick is unplugged, that the default stands in.
    static func pickHint(_ p: AudioPick, _ list: [AudioDevice], _ hint: String, voiceOn: Bool, loaded: Bool = true) -> String {
        let why = loaded && audioRoute(p.uid, list) == .missing ? hint + " “\(p.name)” isn't connected: the system default stands in until it's back." : hint
        return voiceOn ? why + " Voice mode switches when it next starts." : why
    }

    /// Under Engine: what the chosen engine will actually do, and whether it's ready.
    var engineStatus: String {
        switch c.engine {
        case "whisper":
            let m = URL(fileURLWithPath: whisperModel())
            if !FileManager.default.isExecutableFile(atPath: whisperBin()) { return "Not ready: whisper-cli isn't at \(whisperBin()). In a terminal: brew install whisper-cpp" }
            return FileManager.default.fileExists(atPath: m.path) ? "Ready · model \(m.lastPathComponent)" : "Not ready: model \(m.lastPathComponent) is missing. Download a ggml .bin from huggingface.co/ggerganov/whisper.cpp, then choose it below."
        case "openai":
            let m = ud.string(forKey: "openaiModel") ?? "whisper-1"
            if settingsOpenAIKey() != nil { return "Ready · key set · model \(m)" }
            guard let env = openAIEnv.peek() else { return "Looking for OPENAI_API_KEY in your shell…" }
            return env == nil ? "Not ready: no API key. Set one below, or export OPENAI_API_KEY and relaunch." : "Ready · key from OPENAI_API_KEY · model \(m)"
        default:
            return appleOnDevice ? "Ready · transcribes on this Mac; audio never leaves it." : "Ready · on-device recognition isn't available here, so audio goes to Apple's servers."
        }
    }

    /// The voice shortcut's keys and Change…; while recording, an inline prompt in their place.
    @ViewBuilder var shortcutEditor: some View {
        if c.keying {
            Text("Press shortcut… Esc cancels").font(sys(size: DS.TypeRole.label.size, weight: .medium)).foregroundColor(StatusInk.workingInk)
                .padding(.horizontal, DS.Space.s8).frame(height: 22)
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(StatusInk.working, style: StrokeStyle(lineWidth: 1, dash: [3])))
        } else {
            HStack(spacing: DS.Space.s8) { keycaps(c.shortcut); Button("Change…") { actions.recordShortcut() } }
        }
    }

    @ViewBuilder var keyboard: some View {
        box("Chat input") {
            toggleRow("Vim editing", "Esc for normal mode · i or a to insert · v to select.", $c.vim)
            dependent(off: !c.vim) {
                row("Starting mode", "The mode each new message starts in.") {
                    Picker("Starting mode", selection: $c.vimStart) { Text("Insert").tag("insert"); Text("Normal").tag("normal") }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
            }
        }
        shortcuts("In the app", [("New window", "⌘N"), ("Settings", "⌘,"), ("Search settings", "⌘F"), ("Show or hide chat", "⇧⌘C"), ("Live chat on or off (Esc leaves)", "⇧⌘L"),
                                 ("Show or hide terminal", "⇧⌘T"), ("Reload dashboard", "⌘R"), ("Up or down a floor", "⌘↑|⌘↓")])
        shortcuts("While typing in the chat", [("Search chat history", "⌃R"), ("Previous or next sent message", "↑|↓"), ("New line", "⇧↩")])
        shortcuts("In any app", [("Show or hide \(c.name)", "⌃⌥M"), ("Dictate to chat", c.shortcut)])
    }

    /// One column: the label on the left, its keys on one right edge.
    func shortcuts(_ t: String, _ keys: [(String, String)]) -> some View {
        box(t) { ForEach(keys, id: \.0) { a, k in shortcut(a, k) } }
    }
    func shortcut(_ a: String, _ k: String) -> some View {
        ruled(HStack(spacing: DS.Space.s8) {
            Text(a).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: DS.Space.s8)
            if a == "Dictate to chat" { shortcutEditor } else { keycaps(k) }  // the voice shortcut is edited where it's listed
        }.padding(.horizontal, DS.Space.s16).frame(minHeight: DS.Layout.controlHeightLg))
    }

    /// "↑|↓" is either key, as separate caps; a chord is one cap with its modifiers spaced.
    func keycaps(_ k: String) -> some View {
        HStack(spacing: DS.Space.s4) {
            ForEach(Array(k.split(separator: "|").enumerated()), id: \.offset) { i, key in
                if i > 0 { Text("or").font(ds(DS.TypeRole.caption)).foregroundColor(Color(DS.Palette.fgFaint, dark: isDark)) }
                Text(key.count > 4 ? String(key) : key.map(String.init).joined(separator: "\u{2009}")).font(ds(DS.TypeRole.labelSm)).foregroundColor(sub)
                    .padding(.horizontal, DS.Space.s4 + 2).frame(minWidth: 22).frame(height: 20)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(surface)).overlay(RoundedRectangle(cornerRadius: DS.Radius.xs).stroke(edge))
            }
        }
    }

    @ViewBuilder var terminal: some View {
        box("Floors") {
            row("Ride animation", "How long the ride between floors takes. 0: you're just there.") { seconds("Ride animation", $c.rideTime) }
            row("Sidebar slide", "How long the Basement's sidebar takes to slide in. 0: it's just there.") { seconds("Sidebar slide", $c.sidebarSlide) }
        }
        box("Tab names") {
            toggleRow("Name tabs with AI", "Once a tab's output settles, names it from what's on screen. A name you type always wins.", $c.termAutoName)
            dependent(off: !c.termAutoName) {
                ruled(ModelSelector(c: c, title: "Naming model", model: $c.termNameModel, effort: $c.termNameEffort, allowedHarnesses: writerHarnesses, fallbacks: $c.termNameFallbacks, tier: .fast))
            }
        }
    }

    /// A duration: a slider for the usual 0–2s, a field for up to 5s. 0 is off, and each row's hint says so.
    func seconds(_ label: String, _ v: Binding<Double>) -> some View {
        let b = Binding(get: { v.wrappedValue }, set: { if let s = clampedSeconds($0) { v.wrappedValue = s } })
        return HStack(spacing: DS.Space.s8) {
            Slider(value: Binding(get: { min(b.wrappedValue, 2) }, set: { b.wrappedValue = ($0 * 20).rounded() / 20 }), in: 0...2)
                .frame(width: 130).accessibilityLabel(label)  // no `step:`, which draws 41 tick marks
            TextField(label, value: b, format: .number.precision(.fractionLength(0...2))).textFieldStyle(DSField()).multilineTextAlignment(.trailing).frame(width: 52)
            Text("s").foregroundColor(sub)
        }
    }

    @ViewBuilder var hosts: some View {
        let ssh = sshHosts(), env = ProcessInfo.processInfo.environment["GREENLIGHT_HOST"]
        box("Greenlight runs on") {
            row("Host", c.hostCheck.isEmpty ? "Needs ssh key auth. Its workspaces, agents, timer and chat live there; this Mac only shows them." : c.hostCheck) {
                Picker("Host", selection: $c.runHost) {
                    Text("This Mac").tag("local")
                    ForEach(ssh + (c.runHost == "local" || ssh.contains(c.runHost) ? [] : [c.runHost]), id: \.self) { Text($0).tag($0) }
                }.labelsHidden().frame(width: 180, alignment: .trailing)
                Button("Test") { c.testHost() }.help("Test the connection")
            }
            dependent(off: false) {
                row("State folder", "On that host.") { TextField("~/.greenlight", text: $c.runHome).textFieldStyle(DSField()).frame(width: 240) }
                row("Code folder", "Where greenlight.py lives on that host.") { TextField("~/.claude/skills/greenlight", text: $c.runCode).textFieldStyle(DSField()).frame(width: 240) }
            }
        }
        if c.hostPending || env != nil {  // one notice, under the card it's about
            banner(env == nil ? "refresh" : "info", [env.map { "GREENLIGHT_HOST=\($0) is set, and it wins over this setting." },
                                                       c.hostPending ? "Greenlight reads the host at launch. Relaunch to apply." : nil].compactMap { $0 }.joined(separator: " ")) {
                if c.hostPending { Button("Relaunch") { c.relaunch() } }
            }.padding(.top, -DS.Space.s16)
        }
        ScopedObserver(TestHostWorker.shared) { testHost in
            testHostBox(testHost)
        }
        box("The Basement's hosts", aside: "From ~/.ssh/config") {
            row("This Mac's name", "Shown in the Basement's sidebar. Empty: its hostname.") { TextField(localDefault, text: $c.localName).textFieldStyle(DSField()).frame(width: 240) }
            pathRow("laptop", c.localShown) { Text("local").font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim) }
            ForEach(ssh, id: \.self) { h in pathRow("server", h) { if h == host { chip("runs Greenlight") } else { Text("ssh").font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim) } } }
            ruled(HStack {
                note("Every Host in ~/.ssh/config, minus wildcards, git hosts and -ts twins. A new one shows after a relaunch.")
                    .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading).padding(.trailing, DS.Space.s12)
                Button("Edit ~/.ssh/config") { _ = try? Process.run(URL(fileURLWithPath: "/usr/bin/open"), arguments: ["-t", ensureSshConfig()]) }
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12))
        }
    }

    @ViewBuilder func testHostBox(_ testHost: TestHostWorker) -> some View {
        let errorNote = !testHost.policyWriteError.isEmpty ? testHost.policyWriteError : testHost.lastError
        let summary = TestHostWorker.statusSummary(
            enabled: c.testHostEnabled,
            remoteHost: host,
            acPower: testHost.acPower,
            screenLocked: testHost.screenLocked,
            inGuiWindow: TestHostWorker.isInGuiWindow(startHHMM: testHost.guiStartText, endHHMM: testHost.guiEndText),
            running: (uitest || unittest || selftest) ? true : testHost.running,
            errorText: errorNote,
            guiStart: testHost.guiStartText,
            guiEnd: testHost.guiEndText
        )
        let asideText = isLocalHost(host)
            ? "Runs jobs while plugged in: windowless tests during the day, app UI tests \(testHost.guiStartText)–\(testHost.guiEndText) while unlocked."
            : "Connects outbound to \(hostLabel) over your existing SSH route (no Remote Login needed). Runs only while plugged in."
        box("Test host", aside: asideText) {
            row("Use this Mac as a test host", summary) {
                Toggle("Use this Mac as a test host", isOn: $c.testHostEnabled)
                    .labelsHidden().toggleStyle(.switch)
                    .background(UITestTag(id: "testHostToggle"))
            }
            dependent(off: !c.testHostEnabled) {
                row("Wake at 03:00", "One-time admin command so macOS wakes at 02:58 while plugged in. Greenlight never runs sudo for you.") {
                    Button(testHost.copiedWakeCommand ? "Copied" : "Copy command") {
                        testHost.copyWakeCommand()
                    }.background(UITestTag(id: "copyWakeCmd"))
                    Button(testHost.showWakeCommands ? "Hide" : "Show") {
                        testHost.showWakeCommands.toggle()
                    }.background(UITestTag(id: "toggleWakeCmds"))
                }
                if testHost.showWakeCommands {
                    ruled(VStack(alignment: .leading, spacing: DS.Space.s8) {
                        note("Run `\(TestHostWorker.wakeCheckCommand)` first to check existing schedules (`pmset repeat` replaces them). Then run once in Terminal:")
                        Text(TestHostWorker.wakeApplyCommand)
                            .font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).textSelection(.enabled)
                        note("Check or clear repeating schedule later:")
                        Text("\(TestHostWorker.wakeCheckCommand)   ·   \(TestHostWorker.wakeCancelCommand)")
                            .font(ds(DS.TypeRole.code, mono: true)).foregroundColor(sub).textSelection(.enabled)
                    }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
                        .frame(maxWidth: .infinity, alignment: .leading))
                }
            }
        }.onAppear { testHost.refreshSensors() }
            .onReceive(TestHostWorker.sensorRefreshTimer) { _ in
                testHost.refreshSensors()
            }
    }

}

/// Subscribes to a shared `ObservableObject` only while the pane or row that renders it is active,
/// avoiding eager singleton initialization and unrelated Settings re-renders on other tabs.
private struct ScopedObserver<Object: ObservableObject, Content: View>: View {
    @ObservedObject private var object: Object
    @ViewBuilder let content: (Object) -> Content
    init(_ object: Object, @ViewBuilder content: @escaping (Object) -> Content) {
        self._object = ObservedObject(wrappedValue: object)
        self.content = content
    }
    var body: some View { content(object) }
}

/// Holds non-blocking editor discovery state for Settings › General › Editor.
private final class SettingsEditorsStore: ObservableObject, @unchecked Sendable {
    @Published var editors: [TermMetadataCache.EditorInfo] = []
    @Published var loaded = false

    init(peek: SettingsActions.EditorPeek) {
        let initial = peek { [weak self] found in
            guard let target = self else { return }
            DispatchQueue.main.async {
                target.editors = found
                target.loaded = true
            }
        }
        editors = initial.editors
        loaded = initial.loaded
    }
}

private struct SettingsEditorsLoader<Content: View>: View {
    @StateObject private var store: SettingsEditorsStore
    @ViewBuilder let content: ([TermMetadataCache.EditorInfo], Bool) -> Content

    init(peek: @escaping SettingsActions.EditorPeek,
         @ViewBuilder content: @escaping ([TermMetadataCache.EditorInfo], Bool) -> Content) {
        _store = StateObject(wrappedValue: SettingsEditorsStore(peek: peek))
        self.content = content
    }

    var body: some View { content(store.editors, store.loaded) }
}
