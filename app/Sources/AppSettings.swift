import AppKit
import Carbon
import Combine
import Foundation

/// A Settings duration (Ride animation, Sidebar slide) clamped to 0–5 s; nil for NaN or ±∞, which the number field parses
/// from "NaN" / "∞". NaN slips through `min`/`max`, and ∞ is rejected too rather than snapped to 5, so the setter keeps the old value.
func clampedSeconds(_ v: Double) -> Double? { v.isFinite ? min(max(v, 0), 5) : nil }

/// A stored duration, or nil when it's missing or non-finite (a NaN saved before `clampedSeconds` rejected it).
func storedSeconds(_ key: String) -> Double? { (ud.object(forKey: key) as? Double).flatMap(clampedSeconds) }

/// App-wide `ud`-backed preferences, model slots, host/appearance settings, and Settings window state.
/// Shared by main `Core(session: 0)` and every secondary `L1` `Core(session: id)` window so settings stay in sync
/// directly without bidirectional Combine mirror sinks.
final class AppSettings: ObservableObject {
    static let shared = AppSettings()

    static let defaultRoundTimes = ["08:30", "12:30", "16:30", "00:30"]
    static let defaultBannerBudget = 3
    static let defaultAlwaysInterrupt = TelemetryGen.defaultAlwaysInterrupt

    /// Typed UserDefaults keys for model/effort/fallback slots (avoids stringly-typed duplication across the 4 selectors).
    enum ModelPrefKey {
        case chat, design, termName, next
        var modelKey: String {
            switch self {
            case .chat: return "model"
            case .design: return "designModel"
            case .termName: return "termNameModel"
            case .next: return "nextModel"
            }
        }
        var effortKey: String {
            switch self {
            case .chat: return "effort"
            case .design: return "designEffort"
            case .termName: return "termNameEffort"
            case .next: return "nextEffort"
            }
        }
        var fallbacksKey: String {
            switch self {
            case .chat: return "modelFallbacks"
            case .design: return "designFallbacks"
            case .termName: return "termNameFallbacks"
            case .next: return "nextFallbacks"
            }
        }
        var tier: ModelTier { self == .chat ? .capable : .fast }
        var allowedHarnesses: Set<String>? { self == .chat ? nil : writerHarnesses }
    }

    // Synchronous change signals for per-Core side effects (e.g. harness switch, chromeLook, vim mode, away flush).
    let modelDidChange = PassthroughSubject<(old: String, new: String), Never>()
    let verboseDidChange = PassthroughSubject<Bool, Never>()
    let nameDidChange = PassthroughSubject<String, Never>()
    let lookDidChange = PassthroughSubject<Int, Never>()
    let vimDidChange = PassthroughSubject<Bool, Never>()
    let roundTimesDidChange = PassthroughSubject<[String], Never>()
    let awayHoursDidChange = PassthroughSubject<Void, Never>()
    let quietDidChange = PassthroughSubject<Bool, Never>()

    private let persistQ = DispatchQueue(label: "greenlight.settings.persist", qos: .utility)
    private var sentSaveWork: DispatchWorkItem?

    // MARK: Prompt history (shared across windows on this Mac)

    // ponytail: newest first in UserDefaults, 500 kept; this Mac only
    @Published var sent: [Sent] = (try? JSONDecoder().decode([Sent].self, from: ud.data(forKey: "sent") ?? Data())) ?? [] {
        didSet {
            if unittest { ud.set(try? JSONEncoder().encode(sent), forKey: "sent"); return }
            sentSaveWork?.cancel()
            let w = DispatchWorkItem { [weak self] in
                guard let self else { return }
                self.sentSaveWork = nil
                let snapshot = self.sent
                self.persistQ.async {
                    if let d = try? JSONEncoder().encode(snapshot) {
                        DispatchQueue.main.async { ud.set(d, forKey: "sent") }
                    }
                }
            }
            sentSaveWork = w
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: w)
        }
    }

    func flushSent() {
        persistQ.sync {}
        if let w = sentSaveWork {
            w.cancel()
            sentSaveWork = nil
            ud.set(try? JSONEncoder().encode(sent), forKey: "sent")
        }
        persistQ.sync {}
    }

    // MARK: Model slots & favorites

    private func didChangeModelSlot(
        _ slot: ModelPrefKey,
        oldValue: String,
        newValue: String,
        effort: String,
        fallbacks: ReferenceWritableKeyPath<AppSettings, [ModelFallback]?>
    ) {
        ud.set(newValue, forKey: slot.modelKey)
        let current = self[keyPath: fallbacks]
        if let updated = updatingFallbacksAfterPrimaryChange(oldPrimary: oldValue, oldEffort: effort, newPrimary: newValue, saved: current),
           updated != current {
            self[keyPath: fallbacks] = updated
        }
    }

    @Published var model: String = savedModel(ModelPrefKey.chat.modelKey, fallback: "claude-opus-5-5") {
        didSet {
            didChangeModelSlot(.chat, oldValue: oldValue, newValue: model, effort: effort, fallbacks: \.modelFallbacks)
            modelDidChange.send((old: oldValue, new: model))
        }
    }
    @Published var effort: String = ud.string(forKey: ModelPrefKey.chat.effortKey) ?? "medium" {
        didSet { ud.set(effort, forKey: ModelPrefKey.chat.effortKey) }
    }
    @Published var modelFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.chat.fallbacksKey) {
        didSet { persistModelFallbacks(modelFallbacks, forKey: ModelPrefKey.chat.fallbacksKey) }
    }

    // The agent that designs dashboard pages and puck widgets: a Claude model, or a Gemini one through agy.
    @Published var designModel: String = savedModel(ModelPrefKey.design.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.design, oldValue: oldValue, newValue: designModel, effort: designEffort, fallbacks: \.designFallbacks) }
    }
    @Published var designEffort: String = ud.string(forKey: ModelPrefKey.design.effortKey) ?? "low" {
        didSet { ud.set(designEffort, forKey: ModelPrefKey.design.effortKey) }
    }
    @Published var designFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.design.fallbacksKey) {
        didSet { persistModelFallbacks(designFallbacks, forKey: ModelPrefKey.design.fallbacksKey) }
    }
    @Published var designParallel: Int = ud.object(forKey: "designParallel") as? Int ?? 3 {
        didSet { ud.set(designParallel, forKey: "designParallel") }
    }

    /// The terminal's tab names: written by this model once a tab's output settles, unless you named it.
    @Published var termNameModel: String = savedModel(ModelPrefKey.termName.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.termName, oldValue: oldValue, newValue: termNameModel, effort: termNameEffort, fallbacks: \.termNameFallbacks) }
    }
    @Published var termNameEffort: String = ud.string(forKey: ModelPrefKey.termName.effortKey) ?? "low" {
        didSet { ud.set(termNameEffort, forKey: ModelPrefKey.termName.effortKey) }
    }
    @Published var termNameFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.termName.fallbacksKey) {
        didSet { persistModelFallbacks(termNameFallbacks, forKey: ModelPrefKey.termName.fallbacksKey) }
    }
    @Published var termAutoName: Bool = ud.object(forKey: "termAutoName") as? Bool ?? true {
        didSet { ud.set(termAutoName, forKey: "termAutoName") }
    }

    // The agent that writes the hover card's next step (dash.py suggest), ahead of time for every puck whose state moved.
    @Published var nextModel: String = savedModel(ModelPrefKey.next.modelKey, fallback: "claude-haiku-5-5") {
        didSet { didChangeModelSlot(.next, oldValue: oldValue, newValue: nextModel, effort: nextEffort, fallbacks: \.nextFallbacks) }
    }
    @Published var nextEffort: String = ud.string(forKey: ModelPrefKey.next.effortKey) ?? "low" {
        didSet { ud.set(nextEffort, forKey: ModelPrefKey.next.effortKey) }
    }
    @Published var nextFallbacks: [ModelFallback]? = savedModelFallbacks(ModelPrefKey.next.fallbacksKey) {
        didSet { persistModelFallbacks(nextFallbacks, forKey: ModelPrefKey.next.fallbacksKey) }
    }

    /// Starred model + effort pairs, shared by every Settings model selector.
    @Published var modelFavorites: [ModelFavorite] = savedModelFavorites() {
        didSet { if let data = try? JSONEncoder().encode(modelFavorites) { ud.set(data, forKey: "modelFavorites") } }
    }

    // MARK: Chat, appearance & keyboard preferences

    static let defaultAssistantName = "Greenlight"

    static func normalizedAssistantName(_ raw: String?) -> String {
        let trimmed = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? defaultAssistantName : trimmed
    }

    private var lastPersistedName: String = ud.string(forKey: "name") ?? ""

    @Published var name: String = AppSettings.normalizedAssistantName(ud.string(forKey: "name")) {
        didSet {
            let clean = Self.normalizedAssistantName(name)
            if name != clean { name = clean; return }
            if clean == lastPersistedName, ud.string(forKey: "name") == clean { return }
            lastPersistedName = clean
            ud.set(clean, forKey: "name")
            nameDidChange.send(clean)
        }
    }
    @Published var liveLine: Bool = ud.object(forKey: "liveLine") as? Bool ?? true {
        didSet { ud.set(liveLine, forKey: "liveLine") }
    }
    /// Verbose activity: the chat's live log (Feed). Off: the concise view, and chat.py sends no more than it used to.
    @Published var verbose: Bool = ud.bool(forKey: "verboseActivity") {
        didSet {
            ud.set(verbose, forKey: "verboseActivity")
            verboseDidChange.send(verbose)
        }
    }
    @Published var vim: Bool = ud.bool(forKey: "vim") {
        didSet {
            ud.set(vim, forKey: "vim")
            vimDidChange.send(vim)
        }
    }
    @Published var vimStart: String = ud.string(forKey: "vimStart") ?? "insert" {
        didSet { ud.set(vimStart, forKey: "vimStart") }
    }
    @Published var look: Int = 0 {
        didSet { lookDidChange.send(look) }
    }

    func restyle(_ change: () -> Void) {
        change()
        ud.set(darkTheme.name, forKey: "darkTheme")
        ud.set(lightTheme.name, forKey: "lightTheme")
        ud.set(accentName, forKey: "accentName")
        ud.set(themeName, forKey: "themeName")
        if customColors.isEmpty { ud.removeObject(forKey: "themeColors") } else { ud.set(customColors, forKey: "themeColors") }
        applyTheme()
        ud.set(chatFont, forKey: "chatFont")
        ud.set(codeFont, forKey: "codeFont")
        ud.set(fontSize, forKey: "fontSize")
        look += 1
    }

    // MARK: Voice & dictation preferences

    @Published var engine: String = ud.string(forKey: "engine") ?? "apple" {
        didSet { ud.set(engine, forKey: "engine") }
    }
    @Published var voiceMods: Int = ud.object(forKey: "voiceMods") as? Int ?? (controlKey | optionKey) {
        didSet { ud.set(voiceMods, forKey: "voiceMods") }
    }
    @Published var voiceCode: Int = ud.object(forKey: "voiceCode") as? Int ?? kVK_ANSI_V {
        didSet { ud.set(voiceCode, forKey: "voiceCode") }
    }
    @Published var voiceKey: String = ud.string(forKey: "voiceKey") ?? "V" {
        didSet { ud.set(voiceKey, forKey: "voiceKey") }
    }
    var shortcut: String { shortcutName(voiceMods, voiceKey) }

    // MARK: Window, chrome & dashboard preferences

    /// A new error in the diagnostic trail (issue 777): "ask" lights the footer's button, "auto" files it, "manual" never looks.
    @Published var bugReports: String = ud.string(forKey: "bugReports") ?? "ask" {
        didSet {
            if bugReports == "auto", oldValue != "auto" { ud.set(Date().timeIntervalSince1970, forKey: "bugAutoSince") }  // errors already waiting stay yours
            ud.set(bugReports, forKey: "bugReports")
        }
    }
    @Published var menuClick: String = ud.string(forKey: "menuClick") ?? "glance" {
        didSet { ud.set(menuClick, forKey: "menuClick") }
    }
    /// The bundle id of the editor file links and Open in… use; "": Automatic (TermMetadataCache.pickEditor).
    @Published var editor: String = ud.string(forKey: "editor") ?? "" {
        didSet { ud.set(editor, forKey: "editor") }
    }
    @Published var termOpens: String = ud.string(forKey: "termOpens") ?? "pipe" {
        didSet { ud.set(termOpens, forKey: "termOpens") }
    }
    /// The ride between floors, in seconds; 0: a cut. Was the "animations" on/off.
    @Published var rideTime: Double = storedSeconds("rideTime") ?? (ud.object(forKey: "animations") as? Bool == false ? 0 : 0.6) {
        didSet { ud.set(rideTime, forKey: "rideTime") }
    }
    @Published var sidebarSlide: Double = storedSeconds("sidebarSlide") ?? 0.25 {
        didSet { ud.set(sidebarSlide, forKey: "sidebarSlide") }
    }
    @Published var dockIcon: String = {
        let v = ud.string(forKey: "dockIcon") ?? ""
        return ["Default", "Debug"].contains(v) ? v : devDir == nil ? "Default" : "Debug"
    }() {
        didSet {
            ud.set(dockIcon, forKey: "dockIcon")
            showDockIcon()
        }
    }
    func showDockIcon() {
        NSApp.applicationIconImage = Bundle.main.image(forResource: dockIcon == "Debug" ? "GreenlightDebug" : "Greenlight")
    }
    @Published var quiet: Bool = ud.bool(forKey: "quiet") {
        didSet { ud.set(quiet, forKey: "quiet"); quietDidChange.send(quiet) }
    }
    // Empty: the bundled dashboard.html.
    @Published var customPage: Bool = false
    @Published var fluidURL: String = ud.string(forKey: "customPageURL") ?? "" {
        didSet { ud.set(fluidURL, forKey: "customPageURL") }
    }

    // MARK: Host settings

    @Published var localName: String = ud.string(forKey: "localName") ?? "" {
        didSet { ud.set(localName, forKey: "localName") }
    }
    var localShown: String {
        let trimmed = localName.trimmingCharacters(in: .whitespaces)
        return trimmed.isEmpty ? localDefault : trimmed
    }
    /// Settings › Hosts › Test host: lets the connected Greenlight host send test jobs to this Mac via outbound pull worker.
    @Published var testHostEnabled: Bool = ud.bool(forKey: "testHostEnabled") {
        didSet {
            ud.set(testHostEnabled, forKey: "testHostEnabled")
            TestHostWorker.shared.sync(enabled: testHostEnabled, server: host, workerLabel: localShown)
        }
    }
    // Settings › Hosts: where greenlight runs. The globals host/greenlightHome/greenlightCode read these at launch, so a change asks for a relaunch.
    @Published var runHost: String = ud.string(forKey: "host") ?? "local" {
        didSet { ud.set(runHost, forKey: "host"); hostCheck = "" }
    }
    @Published var runHome: String = ud.string(forKey: "greenlightHome") ?? "" {
        didSet {
            runHome.isEmpty ? ud.removeObject(forKey: "greenlightHome") : ud.set(runHome, forKey: "greenlightHome")
            hostCheck = ""
        }
    }
    @Published var runCode: String = ud.string(forKey: "greenlightCode") ?? "" {
        didSet {
            runCode.isEmpty ? ud.removeObject(forKey: "greenlightCode") : ud.set(runCode, forKey: "greenlightCode")
            hostCheck = ""
        }
    }
    @Published var hostCheck: String = ""
    var hostPending: Bool {
        ProcessInfo.processInfo.environment["GREENLIGHT_HOST"] == nil && runHost != host
            || (runHome.isEmpty ? "~/.greenlight" : runHome) != greenlightHome
            || (runCode.isEmpty ? "~/.claude/skills/greenlight" : runCode) != greenlightCode
    }
    /// Test: ssh in (or a shell here) and look for greenlight.py and python3 at the settings' paths.
    func testHost(executor: RemoteExecutor = defaultExecutor, dirs: [String] = SetupFacts.dirs) {
        let h = runHost, code = runCode.isEmpty ? "~/.claude/skills/greenlight" : runCode
        hostCheck = "Checking \(h)…"
        let path = pythonPath(on: h), new = "-c 'import sys; sys.exit(sys.version_info < (3, 12))'"  // path covers one command, so each python3 needs its own
        // An old or missing python3 on PATH: ssh's shell reads no profile, so uv's or Homebrew's is one setup would find by folder
        let other = "for d in \(dirs.map(shellPath).joined(separator: " ")); do \"$d/python3\" \(new) 2>/dev/null && { echo \"pydir $d\"; break; }; done"
        executor.run("\(path)python3 \(new) 2>/dev/null || { d=$(\(other)); if [ -n \"$d\" ]; then echo \"$d\"; elif \(path)command -v python3 >/dev/null; then echo oldpy; exit 3; else echo nopy; exit 3; fi; }; test -f \(shellPath(code))/scripts/greenlight.py && echo ok", on: h) { [weak self] result in
            let out = result.stdout.trimmingCharacters(in: .whitespacesAndNewlines).split(separator: "\n").last.map(String.init) ?? ""
            let rc = result.exitCode
            if let l = result.stdout.split(separator: "\n").first(where: { $0.hasPrefix("pydir /") }) { setPythonDir(String(l.dropFirst(6)), on: h) }
            self?.hostCheck = out == "ok" ? "✓ \(h) is ready: greenlight is at \(code)." : out == "nopy" ? "✗ \(h) has no python3."
                : out == "oldpy" ? "✗ \(h)’s python3 is older than 3.12, which Greenlight needs."
                : rc == 255 || rc == -1 ? "✗ Can't reach \(h). Run “ssh \(h)” in a terminal: it has to connect without asking anything, a password or a yes." : "✗ \(h) has no \(code)/scripts/greenlight.py. \(bundledBackend == nil ? "Clone the repo there." : "Relaunch, and Greenlight offers to install it.")"
        }
    }
    /// Opens the app once `pid` has gone: `open` on an app that's still quitting starts nothing, and `-n`
    /// avoids LaunchServices `-600` while this shell or SSH/tmux subordinates are still exiting. Stops waiting after 30 s.
    static func relaunchArgs(pid: Int32, app: String, maxPolls: Int = 150) -> [String] {
        ["-c", "i=0; while kill -0 \"$1\" 2>/dev/null && [ $i -lt \(max(0, maxPolls)) ]; do sleep 0.2; i=$((i+1)); done; kill -0 \"$1\" 2>/dev/null || open -n \"$0\"", app, "\(pid)"]
    }
    private(set) var reopens = false
    func cancelRelaunch() { reopens = false }
    func relaunch(terminate: () -> Void = { NSApp.terminate(nil) }) {
        reopens = true
        terminate()
    }
    /// From applicationWillTerminate, once nothing can stop the quit.
    func reopenIfAsked() {
        guard reopens else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = Self.relaunchArgs(pid: ProcessInfo.processInfo.processIdentifier, app: Bundle.main.bundlePath)
        try? p.run()
    }

    // MARK: Automation, autonomy, desk & away hours

    @Published var checkInMins: Int = ud.object(forKey: "checkInMins") as? Int ?? 30 {
        didSet { ud.set(checkInMins, forKey: "checkInMins") }
    }
    @Published var watch: Bool = ud.object(forKey: "watch") as? Bool ?? true {
        didSet { ud.set(watch, forKey: "watch") }
    }
    @Published var roundTimes: [String] = ud.stringArray(forKey: "roundTimes") ?? (uitest ? [] : AppSettings.defaultRoundTimes) {
        didSet {
            ud.set(roundTimes, forKey: "roundTimes")
            roundTimesDidChange.send(roundTimes)
        }
    }
    @Published var briefsEnabled: Bool = (ud.object(forKey: "briefsEnabled") as? Bool) ?? true {
        didSet { ud.set(briefsEnabled, forKey: "briefsEnabled") }
    }
    @Published var speakBriefs: Bool = ud.bool(forKey: "speakBriefs") {
        didSet { ud.set(speakBriefs, forKey: "speakBriefs") }
    }
    @Published var bannerBudget: Int = (ud.object(forKey: "bannerBudget") as? Int) ?? (uitest ? -1 : AppSettings.defaultBannerBudget) {
        didSet { ud.set(bannerBudget, forKey: "bannerBudget") }
    }
    @Published var alwaysInterrupt: [String] = ud.stringArray(forKey: "alwaysInterrupt") ?? AppSettings.defaultAlwaysInterrupt {
        didSet { ud.set(alwaysInterrupt, forKey: "alwaysInterrupt") }
    }
    @Published var awayHoursEnabled: Bool = ud.object(forKey: AwayHours.enabledKey) as? Bool ?? true {
        didSet {
            ud.set(awayHoursEnabled, forKey: AwayHours.enabledKey)
            awayHoursDidChange.send(())
        }
    }
    @Published var awayStartMinutes: Int = (ud.object(forKey: AwayHours.startKey) as? Int).map(AwayHours.clampMinutes) ?? AwayHours.defaultStartMinutes {
        didSet {
            let clamped = AwayHours.clampMinutes(awayStartMinutes)
            if awayStartMinutes != clamped { awayStartMinutes = clamped }
            ud.set(clamped, forKey: AwayHours.startKey)
            awayHoursDidChange.send(())
        }
    }
    @Published var awayEndMinutes: Int = (ud.object(forKey: AwayHours.endKey) as? Int).map(AwayHours.clampMinutes) ?? AwayHours.defaultEndMinutes {
        didSet {
            let clamped = AwayHours.clampMinutes(awayEndMinutes)
            if awayEndMinutes != clamped { awayEndMinutes = clamped }
            ud.set(clamped, forKey: AwayHours.endKey)
            awayHoursDidChange.send(())
        }
    }
    @Published var awayInterruptKinds: [String] = AwayHours.savedKinds() {
        didSet {
            let norm = AwayHours.normalizeKinds(awayInterruptKinds)
            if awayInterruptKinds != norm { awayInterruptKinds = norm }
            ud.set(norm, forKey: AwayHours.interruptKey)
            awayHoursDidChange.send(())
        }
    }
    var awayHoursConfig: AwayHours { AwayHours.load(from: ud) }

    // MARK: Settings window UI state

    @Published var settingsOpen: Bool = false
    @Published var settingsTab: String = "General"
    // Settings' own light/dark toggle is gone: appearance is one setting for every window (§2.2).
    @Published var settingsRepo: String = ""  // the hover card's "Edit <repo>'s prompt…": Repositories opens on it

    init() {
        if let raw = ud.string(forKey: "name"), raw != name {
            ud.set(name, forKey: "name")
            lastPersistedName = name
        }
    }
}
