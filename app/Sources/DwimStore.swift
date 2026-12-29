import Combine
import Foundation

/// DWIM (Do What I Mean) fast-path runner & Undo toast queue (`scripts/dwim.py`).
/// Owned per `Core` session and observed directly by `DwimToastBar` so toast updates never invalidate the whole chat view.
final class DwimStore: ObservableObject {
    weak var core: Core?

    @Published var toasts: [DwimToast] = []
    var toast: DwimToast? { toasts.last }
    var latestUndoableToast: DwimToast? { toasts.last(where: { $0.undoable }) }
    var focusName: String?  // the workspace of the window you were last in (noteFocus): what "park this" means
    var launchWorks: [UUID: DispatchWorkItem] = [:]  // each accepted launch keeps its own grace and Undo
    var toastListeners: [UUID: (DwimToast?) -> Void] = [:]
    var toastExpiry = [UUID: UUID]()
    var plans = DwimPlans()

    static var launchGrace = 5.0
    static let toastFor = 8.0, planDeadline = 1.5
    var dwimJSON: (Any) -> String = { o in
        (try? JSONSerialization.data(withJSONObject: o)).map { String(decoding: $0, as: UTF8.self) } ?? "{}"
    }

    init() {}

    func cancelPlans() {
        for text in plans.cancel() {
            core?.msgs.append(Msg(.you, text))
            core?.msgs.append(Msg(.note, "Cancelled before applying."))
        }
    }

    func cancelPendingLaunches() {
        for work in launchWorks.values { work.cancel() }
        launchWorks.removeAll()
        for t in toasts where t.pending { toastListeners.removeValue(forKey: t.id) }
        toasts.removeAll { $0.pending }
    }

    /// A board command: dwim.py plans it from the latest scoped snapshot (the grammar plus System One, under a deadline). Direct
    /// actions get an Undo toast and a short spoken line once applied. Anything else, or no answer within planDeadline, goes to Chief;
    /// `otherwise` gets a note for Chief when dwim.py read a board action it wouldn't do on its own (ambiguous, destructive).
    func dwim(_ text: String, source: String, onToast: ((DwimToast?) -> Void)? = nil, otherwise: @escaping (String) -> Void) {
        guard let c = core else { otherwise(""); return }
        c.active()
        let request = plans.begin(text)
        let t0 = Date()
        let body = dwimJSON(["text": text, "source": source, "focus": focusName ?? "", "pucks": dwimPucks(dwimScopedPucks(c.pucks, c.scope()))])
        var answered = false
        let late = DispatchWorkItem { [weak self] in
            guard let self, self.plans.finish(request), !answered else { return }
            answered = true
            self.core?.log(.greenlight, "dwim", .failed, "no plan in \(Int(Self.planDeadline * 1000)) ms: asked Chief")
            otherwise("")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.planDeadline, execute: late)
        let targetHost = c.chatHost, originTab = c.activeTabID, originHost = c.chatHost
        c.executor.run("\(pyCmd(on: targetHost))/dwim.py plan", on: targetHost, stdin: body) { [weak self] result in
            guard let self, self.plans.finish(request), !answered else { return }
            answered = true; late.cancel()
            let o = result.jsonObject() ?? [:], ms = Int(Date().timeIntervalSince(t0) * 1000)
            NSLog("dwim: %@ in %d ms (dwim.py %@): %@", o["route"] as? String ?? "no answer", ms, "\(o["ms"] ?? "?")", o["why"] as? String ?? "")
            guard o["route"] as? String == "direct" else {
                let why = o["why"] as? String ?? "no answer"
                self.core?.log(.greenlight, "dwim", .status, "to Chief in \(ms) ms: \(why)")
                let verb = o["verb"] as? String ?? ""  // a board action it read but won't do alone: Chief hears why, and asks or confirms
                return otherwise(verb.isEmpty ? "" : "(Greenlight's fast path read this as \(verb) but didn't do it: \(why). Confirm with the user, or ask which, before acting.)\n")
            }
            self.direct(o, text: text, ms: ms, on: targetHost, originTab: originTab, originHost: originHost, onToast: onToast)
        }
    }

    private func direct(_ o: [String: Any], text: String, ms: Int, on targetHost: String, originTab: String, originHost: String, onToast: ((DwimToast?) -> Void)?) {
        guard let c = core else { return }
        let acts = o["actions"] as? [[String: Any]] ?? [], line = o["toast"] as? String ?? "", say = o["say"] as? String ?? line
        let stillActive = c.isActiveTab(originTab, on: originHost)
        c.appendTabMsg(Msg(.you, text), tab: originTab, origin: originHost)  // the chat keeps the record: Chief reads the board, not this
        let pending = o["launch"] as? Bool == true
        let notice = acts.isEmpty ? say : (pending ? "Starting after \(Int(Self.launchGrace)) seconds: \(line)" : "Applying: \(text)") + dwimSkipped(o)
        c.appendTabNote(notice, tab: originTab, origin: originHost)
        c.log(.greenlight, "dwim", .status, "\(o["verb"] as? String ?? "") planned in \(ms) ms: \(notice)")
        if stillActive && c.voice.on {
            c.voice.say(notice, own: true)
            if acts.isEmpty && c.run == nil { c.voice.show(["kind": "list", "eyebrow": "nothing to do", "title": line, "stat": "", "items": []]) }
        }
        if acts.isEmpty { return show(DwimToast(text: line, runHost: targetHost), for: Self.toastFor, onToast: onToast) }
        if pending {  // an agent can't be un-started: it waits out the grace, and Undo cancels it
            let t = DwimToast(text: line + dwimSkipped(o), pending: true, runHost: targetHost)
            show(t, for: nil, onToast: onToast)
            let w = DispatchWorkItem { [weak self] in
                guard let self else { return }
                guard self.launchWorks.removeValue(forKey: t.id) != nil else { return }  // Undo may have cancelled its grace
                var now = t; now.pending = false; self.show(now, for: nil)
                self.apply(o, text: text, id: t.id, on: targetHost, originTab: originTab, originHost: originHost)
            }
            launchWorks[t.id] = w
            DispatchQueue.main.asyncAfter(deadline: .now() + Self.launchGrace, execute: w)
        } else {
            let t = DwimToast(text: "Applying: \(text)", applying: true, runHost: targetHost)
            show(t, for: nil, onToast: onToast)
            apply(o, text: text, id: t.id, on: targetHost, originTab: originTab, originHost: originHost)
        }
    }

    private func apply(_ o: [String: Any], text: String, id: UUID, on targetHost: String, originTab: String, originHost: String) {
        guard let c = core else { return }
        let acts = o["actions"] as? [[String: Any]] ?? []
        let recovery = acts.contains { ["park", "unpark", "hold", "release"].contains($0["verb"] as? String ?? "") }
            ? UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12).lowercased() : nil
        let epoch = c.chatEpoch
        c.executor.run("\(pyCmd(on: targetHost))/dwim.py apply", on: targetHost, stdin: dwimJSON(["text": text, "source": o["source"] ?? "chat", "actions": acts, "undo": recovery ?? ""])) { [weak self] result in
            guard let self, let c = self.core else { return }
            let r = dwimApplyReply(result.stdout, failure: "\(hostDisplayName(targetHost)) didn't answer (exit \(result.exitCode)); outcome unknown", recovery: recovery)
            let errs = r["errors"] as? [String] ?? [], done = r["done"] as? [String] ?? [], unchanged = r["unchanged"] as? [String] ?? [], undo = r["undo"] as? String
            let line = (done.isEmpty ? "Nothing changed" : errs.isEmpty && unchanged.isEmpty ? (o["toast"] as? String ?? "Done") : "Changed \(done.joined(separator: ", "))") + (done.isEmpty ? "" : dwimSkipped(o))
            let sameChat = c.chatEpoch == epoch
            let stillActive = c.isActiveTab(originTab, on: originHost)
            if sameChat {
                if !done.isEmpty {
                    c.appendTabNote(line, tab: originTab, origin: originHost)
                    if stillActive && c.voice.on {
                        c.voice.say(line, own: true)
                        if c.run == nil {
                            c.voice.show(["kind": "list", "eyebrow": "done", "title": line, "stat": "",
                                          "items": done.map { ["label": $0, "detail": ""] }])
                        }
                    }
                }
                if done.isEmpty && errs.isEmpty {
                    c.appendTabNote(line, tab: originTab, origin: originHost)
                    if stillActive && c.voice.on { c.voice.say(line, own: true) }
                }
                if !errs.isEmpty {
                    c.appendTabNote("Didn't finish: " + errs.joined(separator: "; "), tab: originTab, origin: originHost)
                    if stillActive && c.voice.on { c.voice.say("That didn't all work: \(errs.count == 1 ? errs[0] : "\(errs.count) failed").", own: true) }
                }
            }
            c.log(.greenlight, "dwim", errs.isEmpty ? .action : .failed, "applied in \(r["ms"] ?? "?") ms" + (errs.isEmpty ? "" : ": " + errs.joined(separator: "; ")))
            guard var t = self.toasts.first(where: { $0.id == id }) else { return }
            t.undo = undo; t.failed = !errs.isEmpty; t.applying = false
            t.text = errs.isEmpty ? line : done.isEmpty ? "Didn't finish: \(errs.joined(separator: "; "))" : "\(line) · \(errs.count) failed"
            if t.undoing && undo != nil { t.undoing = false; self.show(t, for: nil); return self.undoToast(id) }  // Undo was pressed before the apply came back
            t.undoing = false
            self.show(t, for: Self.toastFor)
        }
    }

    func show(_ t: DwimToast, for secs: Double?, onToast: ((DwimToast?) -> Void)? = nil) {
        if let onToast { toastListeners[t.id] = onToast }
        toasts = keepingToast(toasts, t)
        toastListeners[t.id]?(t)
        let expiry = UUID(); toastExpiry[t.id] = expiry  // an update without a timer invalidates the old one too
        guard let secs else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + secs) { [weak self] in
            if self?.toastExpiry[t.id] == expiry { self?.removeToast(t.id) }
        }
    }

    private func removeToast(_ id: UUID) {
        toasts.removeAll { $0.id == id }
        toastListeners.removeValue(forKey: id)
        toastExpiry.removeValue(forKey: id)
    }

    /// The toast's Undo (and "undo" said in voice mode): cancels a launch still in its grace, or puts the edited goals back.
    func undoToast(_ id: UUID? = nil) {
        guard let c = core, let target = id ?? latestUndoableToast?.id, var t = toasts.first(where: { $0.id == target }), canBeginDwimUndo(t) else { return }
        if t.pending {
            launchWorks.removeValue(forKey: t.id)?.cancel()
            c.msgs.append(Msg(.note, "Cancelled: \(t.text)"))
            if c.voice.on { c.voice.say("Cancelled.", own: true) }
            removeToast(t.id)
            return show(DwimToast(text: "Cancelled", runHost: t.runHost), for: 3)
        }
        guard let u = t.undo else { if t.applying { t.undoing = true; show(t, for: nil) }; return }  // still applying: undone as soon as it's in
        t.undoing = true; show(t, for: nil)
        let targetHost = t.runHost, epoch = c.chatEpoch, originTab = c.activeTabID, originHost = c.chatHost
        c.executor.run("\(pyCmd(on: targetHost))/dwim.py undo \(shellQuote(u))", on: targetHost) { [weak self] result in
            guard let self, let c = self.core else { return }
            let sameChat = c.chatEpoch == epoch
            let stillActive = c.isActiveTab(originTab, on: originHost)
            guard let r = dwimUndoReply(result.stdout, Int(result.exitCode)) else {
                var retry = t; retry.undoing = false; retry.failed = true
                self.show(retry, for: nil)
                if sameChat {
                    c.appendTabNote("Undo didn't finish. Try Undo again.", tab: originTab, origin: originHost)
                    if stillActive && c.voice.on { c.voice.say("Undo didn't finish. Try again.", own: true) }
                }
                c.log(.greenlight, "dwim", .failed, "undo failed (exit \(result.exitCode))")
                return
            }
            let back = r["undone"] as? [String] ?? [], kept = r["kept"] as? [String] ?? []
            let said = r["error"] as? String ?? (back.isEmpty ? "Nothing to undo" : "Undid \(t.text.prefix(1).lowercased() + t.text.dropFirst())")
                + (kept.isEmpty ? "" : ". Left \(kept.joined(separator: ", ")): edited since")
            if sameChat {
                c.appendTabNote(said, tab: originTab, origin: originHost)
                if stillActive && c.voice.on { c.voice.say(back.isEmpty ? said : "Undone.", own: true) }
            }
            c.log(.greenlight, "dwim", r["error"] == nil ? .action : .failed, said)
            if !kept.isEmpty {
                var retry = t; retry.undoing = false; retry.failed = true
                self.show(retry, for: nil)
                if sameChat { c.appendTabNote("Undo the newer edit, then try this Undo again.", tab: originTab, origin: originHost) }
            } else {
                self.removeToast(t.id)
                self.show(DwimToast(text: said, runHost: targetHost), for: 4)
            }
        }
    }
}
