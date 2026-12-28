import SwiftUI

/// Your own bug report (issue 777), while its window is open (no `@State`: see Config.swift). Nothing leaves this Mac before Preview,
/// and nothing is public before File on GitHub.
final class BugReportState: NSObject, ObservableObject, NSWindowDelegate {
    static let shared = BugReportState()
    enum Outcome: Equatable { case filed, missing([String]), drag, form, unsure(String) }
    enum Stage: Equatable { case edit, preview, done(Outcome) }
    enum Tab: Hashable { case words, diagnostics, attachments }

    @Published var title = "" { didSet { titleError = "" } }
    @Published var words = "" { didSet { wordsError = "" } }
    @Published var diagnostics = true
    @Published private(set) var files = [BugFile]() { didSet { looked = false } }  // a new file hasn't been looked at
    @Published var looked = false
    @Published private(set) var stage = Stage.edit
    @Published var tab = Tab.words
    @Published private(set) var busy = ""  // what it's doing, in the footer
    @Published private(set) var titleError = ""
    @Published private(set) var wordsError = ""
    @Published private(set) var refusals = 0  // each time a field is refused: its error has to be in view
    @Published private(set) var error = "" { didSet { detail = ""; detailOpen = false } }
    @Published private(set) var detail = ""  // GitHub's own words for it, behind Details
    @Published var detailOpen = false
    private(set) var report = [String: Any]()  // the preview's reply: `body` is filed as it was shown
    private(set) var on = "", folder: URL?
    private var extras = [URL]()  // what GitHub's form can't be given in its address: Finder shows them too
    private var turn = 0, sending: Process?
    // what leaves the app; the tests swap these
    var close: () -> Void = {}
    var send = sendFile
    var open: (URL) -> Void = { u in if !uitest { NSWorkspace.shared.open(u) } }
    var reveal: ([URL]) -> Void = { u in if !uitest { NSWorkspace.shared.activateFileViewerSelecting(u) } }
    var recordForm: (_ title: String, _ repo: String, _ host: String) -> Void = { title, repo, host in
        guard !uitest, !unittest else { return }
        var ask: [String: Any] = ["op": "record_form", "title": title]
        if !repo.isEmpty { ask["repo"] = repo }
        if !Updater.shared.version.isEmpty { ask["version"] = Updater.shared.version }
        guard let data = try? JSONSerialization.data(withJSONObject: ask) else { return }
        _ = defaultExecutor.run("\(pyCmd(on: host))/diag.py bug", on: host, stdin: String(decoding: data, as: UTF8.self), onFinish: { _ in })
    }
    var tempDir: () -> URL = { FileManager.default.temporaryDirectory }
    static let cleanupQueue = DispatchQueue(label: "greenlight.bug-report-cleanup", qos: .utility)
    static let folderPrefix = "greenlight-report-"
    static let folderMarker = ".greenlight-report"

    var can: String { report["can"] as? String ?? "form" }
    var issue: URL? { (report["url"] as? String).flatMap(URL.init(string:)).flatMap { $0.scheme == "https" ? $0 : nil } }
    var unsaved: Bool {
        switch stage {
        case .edit, .preview, .done(.unsure): break  // unsure: maybe nothing was filed, and this is the only copy
        case .done: return false
        }
        return !(title + words).trimmed.isEmpty || !files.isEmpty
    }
    /// While the preview is made, what it's made from holds still.
    var frozen: Bool { busy == Self.making }
    private static let making = "Putting it together…", filing = "Filing…"
    var ready: Bool { busy.isEmpty && (files.isEmpty || looked) }

    func start(on h: String) {
        turn += 1; on = h
        title = ""; words = ""; diagnostics = true; files = []; stage = .edit; tab = .words; busy = ""; error = ""; report = [:]; extras = []
        let tmp = tempDir()
        folder = Self.makeReportFolder(in: tmp)
        Self.sweepStaleFolders(in: tmp)
    }

    static func makeReportFolder(in tmp: URL, mark: (URL) -> Bool = { FileManager.default.createFile(atPath: $0.path, contents: nil, attributes: [.posixPermissions: 0o600]) }) -> URL? {
        let fm = FileManager.default
        let d = tmp.appendingPathComponent("\(folderPrefix)\(UUID().uuidString)")
        guard (try? fm.createDirectory(at: tmp, withIntermediateDirectories: true)) != nil,
              (try? fm.createDirectory(at: d, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])) != nil else { return nil }
        if mark(d.appendingPathComponent(folderMarker)) { return d }
        _ = rmdir(d.path)  // empty-directory rollback only: never recursively delete unexpected contents
        return nil
    }

    /// Removes marked report folders left for you to drag in, over a day before this call: a sweep that runs late (the Mac slept) never
    /// takes a newer one, and files, symlinks, unmarked folders or non-UUID names sharing the prefix are left alone. Off the main thread:
    /// listing a busy temporary folder takes seconds (#1102).
    private static func sweepStaleFolders(in dir: URL) {
        let cutoff = Date(timeIntervalSinceNow: -86400)
        cleanupQueue.async {
            let fm = FileManager.default
            for name in (try? fm.contentsOfDirectory(atPath: dir.path)) ?? [] where name.hasPrefix(folderPrefix) {
                guard UUID(uuidString: String(name.dropFirst(folderPrefix.count))) != nil else { continue }
                let old = (dir.path as NSString).appendingPathComponent(name)
                guard let attrs = try? fm.attributesOfItem(atPath: old),
                      attrs[.type] as? FileAttributeType == .typeDirectory,
                      let at = attrs[.modificationDate] as? Date, at < cutoff else { continue }
                let marker = (old as NSString).appendingPathComponent(folderMarker)
                guard (try? fm.attributesOfItem(atPath: marker))?[.type] as? FileAttributeType == .typeRegular else { continue }
                try? fm.removeItem(atPath: old)
            }
        }
    }

    func add(_ urls: [URL]) {
        guard let folder, busy.isEmpty else { return }
        let mine = turn
        busy = urls.count == 1 ? "Preparing the file…" : "Preparing \(urls.count) files…"; error = ""
        Task { @MainActor in
            for u in urls {
                guard mine == turn else { return }
                guard files.count < bugFileMax else { error = "GitHub takes \(bugFileMax) files at most"; break }
                do {
                    let url = try await prepareBugFile(u, in: folder, taken: Set(files.map(\.name)))
                    guard mine == turn else { return }
                    files.append(BugFile(url: url, picked: u.lastPathComponent))
                } catch { if mine == turn { self.error = (error as? BugFileError)?.why ?? "A file couldn’t be prepared" } }
            }
            busy = ""
        }
    }
    func remove(_ f: BugFile) { try? FileManager.default.removeItem(at: f.url); files.removeAll { $0 == f }; error = "" }

    func preview() {
        guard ready else { return }
        guard !title.trimmed.isEmpty else { titleError = "Give the report a title"; refusals += 1; return }
        busy = Self.making; error = ""
        ask(["title": title, "body": words, "diagnostics": diagnostics]) { [weak self] r, silent in
            guard let self else { return }
            busy = ""
            guard r["ok"] as? Bool == true else { return refused(r, silent) }
            report = r; tab = .words; stage = .preview
        }
    }
    func back() { if busy.isEmpty { stage = .edit; error = "" } }

    /// File on GitHub: the files first (nothing is public yet), then the report as it was previewed.
    func file() {
        guard stage == .preview, busy.isEmpty else { return }
        error = ""
        if can == "form" { return finishInForm(report["form"] as? String) }
        guard can == "attach", !files.isEmpty else { return submit(nil) }
        sendNext(0, UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased())
    }
    private func sendNext(_ i: Int, _ token: String) {
        guard i < files.count else { return submit(token) }
        busy = files.count == 1 ? "Sending the file…" : "Sending \(i + 1) of \(files.count)…"
        let f = files[i], mine = turn, size = (try? f.url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0
        sending = send(f.url, "\(pyCmd(on: on))/diag.py attach \(token) \(f.name) \(size)", on) { [weak self] ok in
            guard let self, mine == turn else { return }
            sending = nil
            if ok { return sendNext(i + 1, token) }
            busy = ""; error = "\(f.name) didn’t reach \(hostDisplayName(on)), so nothing was filed"
        }
    }
    /// Before the report itself goes out, filing can still be stopped.
    var stoppable: Bool { sending != nil }
    func stop() {
        guard let p = sending else { return }
        turn += 1; sending = nil; busy = ""
        if p.isRunning { p.terminate() }
    }
    private func submit(_ token: String?) {
        busy = Self.filing
        var a: [String: Any] = ["title": report["title"] as? String ?? title, "body": words, "diagnostics": diagnostics, "shown": report["body"] as? String ?? ""]
        if let token { a["token"] = token; a["files"] = files.map(\.name) }
        ask(a, execute: true) { [weak self] r, silent in
            guard let self else { return }
            busy = ""
            if silent != nil || r["unsure"] as? Bool == true {
                stage = .done(.unsure(silent ?? r["reason"] as? String ?? "GitHub didn’t answer")); return
            }
            guard r["ok"] as? Bool == true else { return refused(r, nil) }
            guard r["filed"] as? Bool == true else { return finishInForm(r["url"] as? String) }  // gh went away since the preview
            report["url"] = r["url"]
            let missing = r["missing"] as? [String] ?? []
            if !missing.isEmpty { stage = .done(.missing(missing)) }
            else if token == nil, !files.isEmpty { stage = .done(.drag); showBoth() }
            else { stage = .done(.filed) }
        }
    }
    /// No signed-in gh there: GitHub's own form, with your words in it, and Finder on what to drag into it.
    private func finishInForm(_ url: String?) {
        guard let u = url.flatMap(URL.init(string:)), u.scheme == "https" else { error = "GitHub’s form couldn’t be opened"; return }
        extras = []
        for (name, data) in [("greenlight-diagnostics.json", bundle), ("full-description.txt", long ? Data(words.utf8) : nil)] {
            guard let data else { continue }
            guard let at = folder?.appendingPathComponent(name), (try? data.write(to: at)) != nil else {  // closing would lose what the form can't take
                error = "\(name) couldn’t be saved, so GitHub’s form wasn’t opened"; return
            }
            extras.append(at)
        }
        report["url"] = url
        stage = .done(.form); showBoth()
        let t = (report["title"] as? String ?? title).trimmed
        if !t.isEmpty { recordForm(t, report["repo"] as? String ?? "", on) }
    }
    /// What Finder shows: the files that still have to be dragged in.
    var left: [URL] {
        switch stage {
        case .done(.missing(let names)): return files.filter { names.contains($0.name) }.map(\.url)
        case .done(.drag): return files.map(\.url)
        case .done(.form): return files.map(\.url) + extras
        default: return []
        }
    }
    func showBoth() {
        if let issue { open(issue) }
        if !left.isEmpty { reveal(left) }
    }
    var long: Bool { words.trimmed.unicodeScalars.count > 4000 }  // diag.py puts that much in the form's address
    var bundle: Data? { report["data"].flatMap { try? JSONSerialization.data(withJSONObject: $0, options: [.prettyPrinted, .sortedKeys]) } }

    /// The body as it will be filed: your words, then what Greenlight adds under its rule.
    var body: (words: String, added: String) {
        let b = report["body"] as? String ?? ""
        guard let r = b.range(of: "\n\n---\n", options: .backwards) else { return (b, "") }
        return (String(b[..<r.lowerBound]), String(b[r.upperBound...]))
    }

    private func refused(_ r: [String: Any], _ silent: String?) {
        let why = (silent ?? r["reason"] as? String ?? "The report couldn’t be made").upperFirst
        switch r["blocked"] as? String {
        case "title" where stage == .edit: titleError = why; refusals += 1
        case "description" where stage == .edit: wordsError = why; refusals += 1
        case nil where r["gh"] as? Bool == true: error = "GitHub didn’t take the report, so nothing was filed. Try again."; detail = why
        default: error = why
        }
    }
    /// diag.py report on greenlight's host, with this app's own events (it checks them like its own). `silent`: why there was no answer.
    /// Filing never goes over the shared connection, whose fallback runs a command again.
    private func ask(_ a: [String: Any], execute: Bool = false, _ reply: @escaping ([String: Any], String?) -> Void) {
        let mine = turn, h = on, me = self
        guard let own = try? JSONSerialization.data(withJSONObject: a) else { return }
        Diag.q.async {
            var ask = (try? JSONSerialization.jsonObject(with: own)) as? [String: Any] ?? [:]
            if !execute {
                ask["app_events"] = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n").suffix(500)
                    .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) }
            }
            let input = String(decoding: (try? JSONSerialization.data(withJSONObject: ask)) ?? own, as: UTF8.self)
            DispatchQueue.main.async {
                _ = defaultExecutor.run("\(pyCmd(on: h))/diag.py report --json\(execute ? " --execute" : "")", on: h, stdin: input, mux: !execute, onFinish: { result in
                    guard mine == me.turn else { return }
                    let j = result.jsonObject()
                    reply(j ?? [:], j == nil ? noAnswer(host: h, result: result) : nil)
                })
            }
        }
    }

    // MARK: Its window

    /// What quitting now would lose, or nil: the app asks before it does (applicationShouldTerminate).
    var quitLoses: (title: String, detail: String)? {
        if busy == Self.filing { return ("Your bug report is still being filed.", "If you quit now, you won’t see whether GitHub got it.") }
        guard unsaved else { return nil }
        return ("Quit without filing your bug report?", "What you wrote\(files.isEmpty ? "" : " and the files you added") won’t be kept.")
    }
    func windowShouldClose(_ w: NSWindow) -> Bool {
        if stoppable { stop(); return false }
        guard busy != Self.filing else { NSSound.beep(); return false }  // it's going out: its result has to have somewhere to land
        guard unsaved else { return true }
        let a = NSAlert()
        a.messageText = "Discard this report?"
        a.informativeText = "What you wrote\(files.isEmpty ? "" : " and the files you added") won’t be kept."
        let keep = a.addButton(withTitle: "Keep writing"), discard = a.addButton(withTitle: "Discard")
        keep.identifier = .init("bug:keep"); discard.identifier = .init("bug:discard")  // for the UI tests
        a.beginSheetModal(for: w) { [weak w] r in
            if r == .alertSecondButtonReturn { w?.close() }  // windowWillClose clears it
        }
        return false
    }
    func windowWillClose(_ n: Notification) { closed() }
    func closed() {
        turn += 1; busy = ""
        if left.isEmpty, let folder { try? FileManager.default.removeItem(at: folder) }  // else you're still dragging them in
        folder = nil; files = []; title = ""; words = ""; report = [:]; stage = .edit
    }
}
extension String {
    var trimmed: String { trimmingCharacters(in: .whitespacesAndNewlines) }
    var upperFirst: String { prefix(1).uppercased() + dropFirst() }
}

/// The report's window (brand/DESIGN.md §10.15's form, in a window so you can still use, and capture, the app behind it).
struct BugReportView: View {
    @ObservedObject var settings: AppSettings
    @ObservedObject var ui = BugReportState.shared
    @FocusState private var writing: Bool

    var body: some View {
        let _ = settings.look
        VStack(spacing: 0) {
            Rectangle().fill(line).frame(height: 1)
            switch ui.stage {
            case .edit:
                ScrollViewReader { at in
                    ScrollView { form.padding(DS.Space.s16).disabled(ui.frozen).id("form") }
                        .onChange(of: ui.files.count) { was, now in  // Preview waits for the tick, so bring it into view
                            if now > was { DispatchQueue.main.async { at.scrollTo("form", anchor: .bottom) } }
                        }
                        .onChange(of: ui.refusals) { DispatchQueue.main.async { at.scrollTo("form", anchor: .top) } }
                }
            case .preview: preview.padding(DS.Space.s16)
            case .done(let o): result(o)
            }
            Rectangle().fill(line).frame(height: 1)
            footer
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).tint(accent)
        .background(Button("") { ui.close() }.keyboardShortcut(.cancelAction).opacity(0).accessibilityHidden(true))
    }

    // MARK: Writing it

    private var form: some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            field("What went wrong, in a line", ui.titleError) {
                TextField("Title", text: $ui.title, prompt: Text("The sidebar goes blank after I rename a project").foregroundColor(faint))
                    .textFieldStyle(DSField(invalid: !ui.titleError.isEmpty)).font(ds(DS.TypeRole.body)).labelsHidden()
                    .accessibilityLabel("What went wrong, in a line").background(UITestTag(id: "bug:title"))
            }
            field("What happened, and what you expected", ui.wordsError, help: "This goes on GitHub, in public. Leave out names, paths and secrets.") {
                TextEditor(text: $ui.words).focused($writing).font(ds(DS.TypeRole.bodyCopy)).scrollContentBackground(.hidden)
                    .padding(.horizontal, DS.Space.s4).padding(.vertical, DS.Space.s8).frame(height: 112)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fieldFill))
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(
                        ui.wordsError.isEmpty ? (writing ? Color(accentSet.ring, dark: isDark) : edge) : Color(DS.Palette.statusCrashedBorder, dark: isDark), lineWidth: writing ? 2 : 1))
                    .accessibilityLabel("What happened, and what you expected").background(UITestTag(id: "bug:words"))
            }
            Toggle(isOn: $ui.diagnostics) {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    Text("Include Greenlight’s diagnostics").font(ds(DS.TypeRole.body)).foregroundColor(fg)
                    caption("Event kinds, timings and error classes, with names hashed. No messages or logs.")
                }
            }.toggleStyle(.checkbox).background(UITestTag(id: "bug:diagnostics"))
            if ui.files.isEmpty {
                Button(action: pick) { Label { Text("Add screenshots or video…") } icon: { Image(ds: "attach", size: iconSize(DS.TypeRole.label.size)) } }
                    .disabled(!ui.busy.isEmpty).background(UITestTag(id: "bug:add"))
            } else {
                attachments
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func field<V: View>(_ label: String, _ error: String, help: String = "", @ViewBuilder _ input: () -> V) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text(label).font(ds(DS.TypeRole.label)).foregroundColor(fg).accessibilityHidden(true)
            input()
            if !error.isEmpty { bad(error) } else if !help.isEmpty { caption(help) }
        }
    }

    private var attachments: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack {
                Text("Screenshots and video").font(ds(DS.TypeRole.label)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                Spacer()
                Button("Add…", action: pick).buttonStyle(.borderless).foregroundColor(quiet).disabled(!ui.busy.isEmpty)
            }
            ForEach(ui.files) { f in
                row(f) {
                    Button("Look") { ui.open(f.url) }.controlSize(.small).accessibilityLabel("Look at \(f.picked)")
                    Button { ui.remove(f) } label: {
                        Image(ds: "trash", size: iconSize(DS.TypeRole.label.size)).foregroundColor(ui.busy.isEmpty ? sub : faint)
                            .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm).contentShape(Rectangle())
                    }.buttonStyle(.plain).help("Remove").accessibilityLabel("Remove \(f.picked)").disabled(!ui.busy.isEmpty)
                }
            }
            banner(VStack(alignment: .leading, spacing: DS.Space.s12) {
                note("Greenlight can’t check what’s in a picture. A screenshot can show private repos, IP addresses, emails and terminal text, and anyone can open it once it’s filed.")
                Toggle(ui.files.count == 1 ? "I’ve looked at the file, and it’s fine to make public" : "I’ve looked at each file, and they’re fine to make public", isOn: $ui.looked).toggleStyle(.checkbox).font(ds(DS.TypeRole.body))
                    .padding(.leading, iconSize(DS.TypeRole.body.size) + DS.Space.s8).background(UITestTag(id: "bug:looked"))
            })
        }
    }
    private func row<V: View>(_ f: BugFile, published: Bool = false, @ViewBuilder _ actions: () -> V) -> some View {
        HStack(spacing: DS.Space.s8) {
            Image(ds: "file", size: iconSize(DS.TypeRole.body.size)).foregroundColor(sub).accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 0) {
                Text(published ? f.name : f.picked).font(ds(DS.TypeRole.body)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                caption(f.video ? "Video" : "Image")
            }
            Spacer(minLength: DS.Space.s8)
            actions()
        }.padding(.horizontal, DS.Space.s12).frame(minHeight: DS.Space.s48)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.elementHover, dark: isDark)))
            .background(UITestTag(id: "bug:file:\(f.name)"))
    }
    private func pick() {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = true; p.canChooseDirectories = false; p.allowedContentTypes = bugFileTypes
        p.message = "PNG, JPEG, GIF, WebP and SVG up to 10 MB. MP4, MOV and WebM up to 100 MB."; p.prompt = "Add"
        let done: (NSApplication.ModalResponse) -> Void = { if $0 == .OK { ui.add(p.urls) } }
        if let w = NSApp.keyWindow { p.beginSheetModal(for: w, completionHandler: done) } else { p.begin(completionHandler: done) }
    }

    // MARK: Before it's public

    private var preview: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text("This is the whole report").font(ds(DS.TypeRole.titleSm)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                Text("It will be public on github.com/\(ui.report["repo"] as? String ?? "cbarraford/greenlight").")
                    .font(ds(DS.TypeRole.body)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
            }
            Picker("Part of the report", selection: $ui.tab) {
                Text("Your words").tag(BugReportState.Tab.words)
                Text("Diagnostics").tag(BugReportState.Tab.diagnostics)
                if !ui.files.isEmpty { Text("Attachments").tag(BugReportState.Tab.attachments) }
            }.pickerStyle(.segmented).labelsHidden().fixedSize()
            switch ui.tab {
            case .words: well(ui.words.trimmed.isEmpty ? "(no description)" : ui.body.words, title: ui.report["title"] as? String ?? "")
            case .diagnostics: well(ui.body.added)
            case .attachments:
                ScrollView {
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        ForEach(ui.files) { f in row(f, published: true) { Button("Look") { ui.open(f.url) }.controlSize(.small).accessibilityLabel("Look at \(f.name)") } }
                        caption(ui.files.count == 1 ? "You said this is fine to make public. Greenlight hasn’t checked what’s in it." : "You said these are fine to make public. Greenlight hasn’t checked what’s in them.")
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if ui.can == "form" {
                banner(note("gh isn’t signed in on \(hostDisplayName(ui.on)), so GitHub’s form opens in your browser with \(ui.long ? "the start of your description" : "your words") in it."
                     + (ui.long ? " It takes the first 4,000 characters, so the full text goes in a file." : "")
                     + (ui.files.isEmpty && ui.bundle == nil && !ui.long ? "" : " Finder shows the rest, ready to drag in.")))
            } else if ui.can == "file", !ui.files.isEmpty {
                banner(note("gh on \(hostDisplayName(ui.on)) can’t upload files to this repo. Greenlight files the text, then opens the issue and shows your files in Finder, ready to drag in."))
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    // MARK: After

    private func result(_ o: BugReportState.Outcome) -> some View {
        let n = ui.left.count, them = n == 1 ? "it" : "them"
        let (icon, title, text): (String, String, String) = switch o {
        case .filed: ("done", "Filed", "Thank you. The issue is public on GitHub.")
        case .missing: ("alert", "Filed, but \(n == 1 ? "a file is" : "\(n) files are") missing", "GitHub has the report. Open the issue and drag \(them) into a comment.")
        case .drag: ("done", "Filed. Now drag your \(n == 1 ? "file" : "files") in", "The issue is open in your browser, and Finder shows \(n == 1 ? "the file" : "the files"). Drag \(them) into a comment there.")
        case .form: ("external", "Finish on GitHub", "GitHub’s form is open in your browser with \(ui.long ? "the start of your description" : "your words") in it."
                     + (n == 0 ? "" : " Drag in what Finder shows, then submit it."))
        case .unsure(let why): ("alert", "This may already be filed", "\(why.upperFirst). Look for it on GitHub before you try again.")
        }
        return VStack(spacing: DS.Space.s8) {
            Image(ds: icon, size: DS.Space.s16 + DS.Space.s4).foregroundColor(faint).accessibilityHidden(true)
            Text(title).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
            Text(text).font(ds(DS.TypeRole.body)).foregroundColor(dim).frame(maxWidth: 400).fixedSize(horizontal: false, vertical: true)
            HStack(spacing: DS.Space.s8) {
                if case .unsure = o {
                    Button("Open the issue list") { ui.open(URL(string: "https://github.com/\(ui.report["repo"] as? String ?? "cbarraford/greenlight")/issues")!) }
                } else if o == .filed {
                    Button("Open the issue") { ui.showBoth() }
                } else {
                    Button(n == 0 ? "Open the form again" : o == .form || o == .drag ? "Show both again" : "Open the issue and show \(them) in Finder") { ui.showBoth() }
                }
            }.padding(.top, DS.Space.s4)
        }.multilineTextAlignment(.center).padding(DS.Space.s16).frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // MARK: Pieces

    private var footer: some View {
        HStack(spacing: DS.Space.s8) {
            if ui.stage == .preview { Button("Back") { ui.back() }.buttonStyle(.borderless).foregroundColor(quiet).disabled(!ui.busy.isEmpty) }
            if !ui.busy.isEmpty {
                ProgressView().controlSize(.small)
                caption(ui.busy)
                if ui.stoppable { Button("Stop") { ui.stop() }.buttonStyle(.borderless).foregroundColor(dim) }
            } else if !ui.error.isEmpty {
                bad(ui.error)
                if !ui.detail.isEmpty {
                    Button("Details") { ui.detailOpen = true }.buttonStyle(.borderless).foregroundColor(dim).background(UITestTag(id: "bug:details"))
                        .popover(isPresented: $ui.detailOpen, arrowEdge: .top) {
                            ScrollView { Text(ui.detail).font(ds(DS.TypeRole.code)).foregroundColor(fg).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading).padding(DS.Space.s12) }
                                .frame(width: 360, height: 120)
                        }
                }
            } else if ui.stage == .edit, !ui.files.isEmpty, !ui.looked { caption("Tick the box above, or remove the \(ui.files.count == 1 ? "file" : "files")") }
            Spacer(minLength: DS.Space.s8)
            switch ui.stage {
            case .edit:
                Button("Cancel") { ui.close() }
                Button("Preview…") { ui.preview() }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).disabled(!ui.ready).background(UITestTag(id: "bug:preview"))
            case .preview:
                if ui.bundle != nil { Button("Save bundle…", action: save) }
                Button(ui.can == "form" ? "Open GitHub’s form" : "File on GitHub") { ui.file() }
                    .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).disabled(!ui.busy.isEmpty).background(UITestTag(id: "bug:file"))
            case .done(let o):
                if case .unsure = o { Button("Back to the report") { ui.back() } }
                Button("Done") { ui.close() }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).background(UITestTag(id: "bug:done"))
            }
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
    }
    private func save() {
        guard let d = ui.bundle else { return }
        let s = NSSavePanel()
        s.nameFieldStringValue = "greenlight-bug-report.json"
        if s.runModal() == .OK, let u = s.url { try? d.write(to: u) }
    }
    /// A quiet button's text: its own colour would hide that it's disabled.
    private var quiet: Color { ui.busy.isEmpty ? dim : faint }
    private func caption(_ t: String) -> some View { Text(t).font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true) }
    private func bad(_ t: String) -> some View {
        Label { Text(t).fixedSize(horizontal: false, vertical: true) } icon: { Image(ds: "crashed", size: iconSize(DS.TypeRole.caption.size)) }
            .font(ds(DS.TypeRole.caption)).foregroundColor(Color(DS.Palette.statusCrashedFg, dark: isDark))
    }
    private func note(_ t: String) -> some View {
        HStack(alignment: .top, spacing: DS.Space.s8) {
            Image(ds: "info", size: iconSize(DS.TypeRole.body.size)).foregroundColor(sub).accessibilityHidden(true)
            Text(t).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
        }
    }
    /// §10.21's neutral banner. (Functions, not ViewModifiers: one with no inputs isn't drawn again when the look changes.)
    private func banner<V: View>(_ v: V) -> some View {
        v.padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading).background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(surface))
    }
    private func well(_ text: String, title: String = "") -> some View {
        ReadOnlyText(text: text, title: title, color: fg).frame(maxWidth: .infinity, maxHeight: .infinity).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.bgSunken, dark: isDark)))
            .clipShape(RoundedRectangle(cornerRadius: DS.Radius.sm)).overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(edge))
    }
}

/// Long text to read and copy: a `Text` this size stutters as it scrolls. Prose under its title, or `mono` without one.
private struct ReadOnlyText: NSViewRepresentable {
    let text: String, title: String, color: Color
    func makeNSView(context: Context) -> NSScrollView {
        let s = NSTextView.scrollableTextView(), t = s.documentView as! NSTextView
        t.isEditable = false; t.drawsBackground = false; s.drawsBackground = false
        t.textContainerInset = NSSize(width: DS.Space.s8, height: DS.Space.s8)
        return s
    }
    func updateNSView(_ s: NSScrollView, context: Context) {
        let t = s.documentView as! NSTextView, mono = title.isEmpty, all = mono ? text : "\(title)\n\n\(text)"
        let size = (mono ? DS.TypeRole.caption.size : DS.TypeRole.body.size) * fontSize / 13
        if t.string != all { t.string = all; t.scroll(.zero) }
        t.font = mono ? .monospacedSystemFont(ofSize: size, weight: .regular) : .systemFont(ofSize: size)
        if !mono { t.textStorage?.addAttribute(.font, value: NSFont.systemFont(ofSize: size, weight: .semibold), range: NSRange(location: 0, length: title.utf16.count)) }
        t.textColor = NSColor(color)
    }
}
