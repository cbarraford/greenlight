import AppKit
import Combine
import Foundation
import WebKit

/// Builds the handler-less, single-file-sandboxed WKWebView shared by the voice stage, typed chat canvas, and canvas popout.
enum StageWebViewFactory {
    static func make(url: URL?, nav: Voice.StageNav, appearance: NSAppearance? = nil) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        UITestServer.installErrorCollector(cfg)
        let v = WKWebView(frame: .zero, configuration: cfg)  // no message handlers: nothing on the stage can reach the app
        Diag.track(v)
        v.navigationDelegate = nav
        v.uiDelegate = nav
        v.setValue(false, forKey: "drawsBackground")
        if let appearance { v.appearance = appearance }
        if let url { v.loadFileURL(url, allowingReadAccessTo: url) }
        return v
    }
}

/// Builds the safe CSS-variable statement applied to stage.html across voice stage, chat canvas, and canvas popout.
func stageThemeScript(themeVars: String, look: Look, motionVars: String, surface: String? = nil) -> String {
    let surf = surface.map { " document.body.dataset.surface = '\($0)';" } ?? ""
    return "(s => { \(themeVars) \(look.vars) \(motionVars)\(surf) })(document.documentElement.style)"
}

/// Applies theme, look, and motion variables to a stage WKWebView.
func applyStageTheme(to web: WKWebView, voice: Voice, themeVars: String, surface: String? = nil) {
    web.appearance = voice.stageAppearance
    let script = stageThemeScript(themeVars: themeVars, look: voice.look, motionVars: voice.motionVars, surface: surface)
    web.evaluateJavaScript(script)  // safety-ok: app-generated theme CSS variable statements only
}

/// The canvas in typed chat (#208): the stage's own page in a panel above the transcript, drawn when a typed reply has a
/// ```stage block or a table (which the transcript can't draw). Collapsing it is remembered.
final class Canvas: ObservableObject {
    @Published var has = false
    @Published var collapsed = ud.bool(forKey: "canvasCollapsed") {
        didSet {
            ud.set(collapsed, forKey: "canvasCollapsed")
            if collapsed {
                if webLoaded { web.setPagePaused(true) }
            } else {
                fresh = false
                restoreIfBlanked()
                if webLoaded { web.setPagePaused(false) }
                let scroll = nextFitScrolls
                DispatchQueue.main.async { [weak self] in self?.fit(scrollToBottom: scroll) }  // your place in the transcript stays; refit once shown
            }
        }
    }
    private var nextFitScrolls = true
    @Published var fresh = false  // drawn while collapsed: its header says so
    @Published var height: CGFloat = Canvas.preferredHeight ?? Canvas.tallest  // the panel's body: the height you dragged it to, else its content's, up to `tallest`
    static let tallest: CGFloat = 280, shortest: CGFloat = 96, tallestDragged: CGFloat = 720
    /// The height you dragged the panel to (#14), kept; nil: it fits its content.
    static var preferredHeight: CGFloat? { let h = ud.double(forKey: "canvasHeight"); return h > 0 ? canvasHeight(CGFloat(h)) : nil }
    /// Drags the panel to `h` (clamped); nil goes back to fitting its content.
    func prefer(_ h: CGFloat?) {
        ud.set(h.map { Double(canvasHeight($0)) } ?? 0, forKey: "canvasHeight")
        if let h { height = canvasHeight(h); core?.canvasTick += 1 } else { fit() }
    }
    /// The latest card drawn (#14): Copy Markdown copies it, Pop out shows it in its own window.
    private(set) var last: (f: String, arg: Any)?
    var markdown: String { last.map { stageMarkdown($0.f, $0.arg) } ?? "" }
    private var targets = StageTargets()
    private var pop: CanvasPopout?
    weak var core: Core?
    private var nav: Voice.StageNav?, pending = [(String, [Any])]()
    var queued: Int { pending.count }  // calls waiting for the page (tests)
    var isStageReady: Bool { nav?.ready == true }
    private(set) var webLoaded = false
    private(set) var blanked = false
    /// Returns `web` only if already instantiated, so passive probes never force-create a hidden WebView.
    var loadedWeb: WKWebView? { webLoaded ? web : nil }
    var loadedPopoutWeb: WKWebView? { pop?.loadedWeb }
    private(set) lazy var web: WKWebView = {
        webLoaded = true
        let u = page("stage"), n = Voice.StageNav(u); nav = n
        n.ws = { [weak self] a, i in guard let self, let t = self.targets.target(i) else { return }; self.core?.stageAct(a, t.name, host: t.host) }
        n.loaded = { [weak self] in self?.flush() }
        return StageWebViewFactory.make(url: u, nav: n)
    }()
    func draw(_ f: String, _ arg: Any, scrollToBottom: Bool = true) {
        has = true; last = (f, arg); nextFitScrolls = scrollToBottom; pending.append((f, [arg])); if collapsed { fresh = true }
        if blanked {
            blanked = false
            if webLoaded, let u = page("stage") {
                nav?.ready = false
                web.loadFileURL(u, allowingReadAccessTo: u)
            }
        } else if nav?.ready == true {
            flush()
        } else {
            _ = web
        }
        if scrollToBottom { core?.canvasTick += 1 }  // the transcript keeps its newest reply in view as the panel changes
    }
    /// Opens an inline reply visual in the shared Canvas or its floating popout without shifting the transcript's reading position (#1308).
    func inspect(_ block: ReplyBlock, popout: Bool = false) {
        guard let payload = block.stageCallPayload() else { return }
        if popout {
            guard let c = core else { return }
            let p = pop ?? CanvasPopout(onClose: { [weak self] in self?.pop = nil })
            pop = p
            p.show(payload.f, payload.arg, core: c, targets: targets)
            Diag.event("action", ["cmd": "canvas_popout"])
            return
        }
        nextFitScrolls = false
        if collapsed { collapsed = false }
        draw(payload.f, payload.arg, scrollToBottom: false)
        Diag.event("action", ["cmd": "canvas_expand"])
    }
    /// Blanks the hidden/collapsed canvas WebView (releasing stage.html DOM/canvas memory) while preserving `last` for instant reload on reveal.
    func evictIfHidden() {
        guard webLoaded, !blanked else { return }
        let hidden = !has || collapsed || web.window == nil || web.window?.isVisible == false
        guard hidden else { return }
        web.stopLoading()
        web.loadHTMLString("", baseURL: nil)
        nav?.ready = false
        blanked = true
    }
    /// Reloads `stage.html` and replays the last card if the canvas was blanked while hidden.
    func restoreIfBlanked() {
        guard blanked, has, !collapsed, webLoaded else { return }
        blanked = false
        if pending.isEmpty, let last { pending.append((last.f, [last.arg])) }
        if let u = page("stage") {
            nav?.ready = false
            web.loadFileURL(u, allowingReadAccessTo: u)
        }
    }
    /// The look, the app's theme and the motion setting, now: on each draw, and when any of them changes (Voice.look and
    /// thinkingMotion call it). The page also learns it's the canvas: no voice hints there.
    func retheme() {
        guard let c = core, !blanked, nav?.ready == true else { return }
        applyStageTheme(to: web, voice: c.voice, themeVars: delegate.themeVars(), surface: "canvas")
        pop?.retheme(core: c)
    }
    /// A new conversation: nothing of the last one stays, its cards (the page's history) included, nor a draw still waiting.
    /// Blanks the WebView instead of eagerly reloading `stage.html` so an empty canvas keeps zero active stage animations.
    func reset() {
        has = false; fresh = false; pending = []; height = Canvas.preferredHeight ?? Canvas.tallest; last = nil
        targets = StageTargets()  // the new page knows none of the old indexes
        if webLoaded {
            nav?.ready = false
            web.stopLoading()
            web.loadHTMLString("", baseURL: nil)
            blanked = true
        }
    }
    private func fit(scrollToBottom: Bool = true) {
        guard !blanked, nav?.ready == true, has, !collapsed else { return }
        if let h = Canvas.preferredHeight { height = h; return }  // you sized it: it stays that size
        let js = "(() => { const s = document.getElementById('s'); if (!s) return 0; if (s.classList.contains('frame')) return 280; const t = s.getBoundingClientRect().top, p = parseFloat(getComputedStyle(s).paddingBottom) || 24; return [...s.children].reduce((a, e) => Math.max(a, e.getBoundingClientRect().bottom - t), 0) + p; })()"
        web.evaluateJavaScript(js) { [weak self] h, _ in  // safety-ok: a constant expression, no data in it
            guard let self, let h = h as? Double, h > 0 else { return }
            self.height = min(Canvas.tallest, max(Canvas.shortest, CGFloat(h.rounded(.up))))
            if scrollToBottom { self.core?.canvasTick += 1 }
        }
    }
    private func flush() {
        guard let c = core, !blanked, nav?.ready == true else { return }
        retheme()
        web.setPagePaused(collapsed || !has)
        guard has, !pending.isEmpty else { return }
        web.callJS("stage.targets", [targets.update(c.pucks)])  // the workspaces its rows and chips link to (#14)
        web.callJS("stage.refs", [refStatus(c.pucks)])  // the snapshot's MRs as chips: a table's refs say their status
        pending.forEach { web.callJS($0.0, $0.1) }; pending = []
        let scroll = nextFitScrolls
        nextFitScrolls = true
        fit(scrollToBottom: scroll)
    }
    /// Copy Markdown (#14): the latest card as Markdown on the clipboard. False when there's nothing to copy.
    @discardableResult func copyMarkdown() -> Bool {
        let md = markdown
        guard !md.isEmpty else { return false }
        NSPasteboard.general.clearContents(); NSPasteboard.general.setString(md, forType: .string)
        Diag.event("action", ["cmd": "canvas_copy"])
        return true
    }
    /// Pop out (#14): the latest card in a floating window of its own, the same page and look; one window, brought up to date.
    func popOut() {
        guard let c = core, let last else { return }
        let p = pop ?? CanvasPopout(onClose: { [weak self] in self?.pop = nil })
        pop = p
        p.show(last.f, last.arg, core: c, targets: targets)
        Diag.event("action", ["cmd": "canvas_popout"])
    }
}
/// Drags the canvas between its shortest and the tallest it can be dragged to, on whole points.
func canvasHeight(_ h: CGFloat) -> CGFloat { min(Canvas.tallestDragged, max(Canvas.shortest, h.rounded())) }

/// The canvas's card in its own floating window (#14): a fresh stage page with no message handlers, like the canvas's own,
/// drawn once with the card and the workspaces its links go to (its own copy of the list, so its indexes stay its own).
final class CanvasPopout: NSObject, NSWindowDelegate {
    private var window: NSPanel?, web: WKWebView?, nav: Voice.StageNav?, targets = StageTargets()
    var loadedWeb: WKWebView? { web }
    private let onClose: () -> Void
    init(onClose: @escaping () -> Void) { self.onClose = onClose }
    func show(_ f: String, _ arg: Any, core c: Core, targets t: StageTargets) {
        targets = t
        let w = window ?? makeWindow(core: c)
        let keys = targets.update(c.pucks)
        let draw = { [weak self, weak c] in
            guard let self, let c, let web = self.web else { return }
            applyStageTheme(to: web, voice: c.voice, themeVars: delegate.themeVars(), surface: "canvas")
            web.callJS("stage.targets", [keys]); web.callJS("stage.refs", [refStatus(c.pucks)]); web.callJS(f, [arg])
        }
        if nav?.ready == true, let u = page("stage") { nav?.loaded = draw; nav?.ready = false; web?.loadFileURL(u, allowingReadAccessTo: u) }  // a clean page: only this card
        else { nav?.loaded = draw }
        w.makeKeyAndOrderFront(nil)
    }
    private func makeWindow(core c: Core) -> NSPanel {
        let u = page("stage"), n = Voice.StageNav(u)
        n.ws = { [weak self, weak c] a, i in guard let self, let t = self.targets.target(i) else { return }; c?.stageAct(a, t.name, host: t.host) }
        let v = StageWebViewFactory.make(url: u, nav: n)
        let w = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 560, height: 460), styleMask: [.titled, .closable, .resizable, .miniaturizable, .utilityWindow],
                        backing: .buffered, defer: false)
        w.title = "Canvas"; w.isFloatingPanel = true; w.hidesOnDeactivate = false; w.isReleasedWhenClosed = false
        w.backgroundColor = dsDynamic { DS.Palette.bgSurface }; w.minSize = NSSize(width: 320, height: 200)
        w.contentView = v; w.delegate = self
        if !w.setFrameUsingName("canvas-popout") { w.center() }
        w.setFrameAutosaveName("canvas-popout")
        window = w; web = v; nav = n
        return w
    }
    func retheme(core c: Core) {
        window?.backgroundColor = dsDynamic { DS.Palette.bgSurface }
        guard nav?.ready == true, let web else { return }
        applyStageTheme(to: web, voice: c.voice, themeVars: delegate.themeVars(), surface: "canvas")
    }
    func windowWillClose(_ notification: Notification) {
        web?.navigationDelegate = nil; web?.uiDelegate = nil
        window = nil; web = nil; nav = nil
        onClose()
    }
}

/// Settings ▸ Thinking visual's choices, in its order: stage.html's VISUALS ids (sent as data-visual) and their names.
enum ThinkingVisual: String, CaseIterable {
    case phyllotaxis, murmuration, sieve, contour, flow
    var name: String {
        switch self {
        case .phyllotaxis: return "Phyllotaxis"
        case .murmuration: return "Murmuration"
        case .sieve: return "Prime sieve"
        case .contour: return "Contour lines"
        case .flow: return "Flow field"
        }
    }
}
