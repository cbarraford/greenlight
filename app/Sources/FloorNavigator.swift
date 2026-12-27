import AppKit
import Foundation
import SwiftUI
import WebKit

/// A floor's window (Center, a Basement). As a full-screen window's guest (joinShare, guestLook) it looks full screen too:
/// - it keeps the host's whole frame: AppKit holds a titled window below the menu bar on every order-in and setFrame, which on
///   a display without a notch left the host's top 30 pt showing above it;
/// - with its title bar hidden, none of it is the title bar's, so its views get no safe-area inset there (a web view's page
///   would start below an empty band).
class FloorWindow: NSWindow {
    var guest = false { didSet { contentView?.needsLayout = true } }
    override func constrainFrameRect(_ r: NSRect, to s: NSScreen?) -> NSRect { guest ? r : super.constrainFrameRect(r, to: s) }
    override var contentLayoutRect: NSRect {  // fullSizeContentView: its title bar is hidden (guestLook)
        guest && styleMask.contains(.fullSizeContentView) ? NSRect(origin: .zero, size: frame.size) : super.contentLayoutRect
    }
}

extension App {
    // MARK: One window size for every floor (issue 177): Center, the Basement and the Pipe share a frame and a Space

    /// Center's smallest frame: its dashboard, and the chat pane when it's docked. The orb's terminal window has it too.
    var centerMinSize: NSSize { App.centerMinSize(pane: !greenlight.chatOut && !chatHidden) }
    /// A Greenlight Center window's least size: room for the chat pane beside the dashboard while it's there.
    static func centerMinSize(pane: Bool) -> NSSize { NSSize(width: pane ? App.paneMinWidth : 480, height: 520) }
    /// The chat divider's default: the chat 440 wide, the dashboard at least 480.
    static func defaultDivider(_ sp: NSSplitView) { sp.setPosition(max(480, sp.bounds.width - 440), ofDividerAt: 0) }
    /// The full-screen window a floor switch left (`host`, kept in its Space underneath) and the floor shown over it (`guest`,
    /// a full-screen auxiliary at its frame), so every floor stays on that one Space. `frame`: the guest's to go back to.

    /// A floor switch from `from` to `to`: `to` takes `from`'s frame, so the size never changes. Out of a full-screen
    /// window, `to` joins that window's Space rather than making one of its own; back to it, the guest steps out again.
    func hand(_ to: NSWindow, from: NSWindow?) {
        guard let from, from !== to else { return }
        if let sh = fsShare, to === sh.guest, from !== sh.host { leaveShare(); stepAside(to) }  // a window on another monitor takes the guest back; shown again by its caller
        if let sh = fsShare, from === sh.host || from === sh.guest {
            if to === sh.guest { return }
            leaveShare()
            if to !== sh.host, !to.styleMask.contains(.fullScreen) { joinShare(to, host: sh.host) }  // one in full screen keeps its own Space
            return
        }
        guard !to.styleMask.contains(.fullScreen) else { return }  // its own Space already: macOS takes you there
        if from.styleMask.contains(.fullScreen) { return joinShare(to, host: from) }
        let f = sharedFrame(from.frame, min: to.minSize, in: from.screen?.visibleFrame)
        if f != to.frame { to.setFrame(f, display: false) }
    }
    func joinShare(_ g: NSWindow, host: NSWindow, restoreFrame: NSRect? = nil) {
        let was = fsShare?.guest
        leaveShare()  // one share at a time: another monitor's full-screen window takes the guest over
        if let was, was !== g, was.isVisible { guestLook(was, on: false) }  // the other one's guest stays up: its own title bar back (unguest the rest once out of sight)
        restoreFrames[ObjectIdentifier(g)] = nil  // back in before it was out of sight
        let zb = g.standardWindowButton(.zoomButton)
        fsShare = (host, g, restoreFrame ?? preFullScreen[ObjectIdentifier(host)] ?? sharedFrame(g.frame, min: g.minSize), (zb?.target, zb?.action))
        g.collectionBehavior.remove([.fullScreenPrimary, .fullScreenNone])
        g.collectionBehavior.insert(.fullScreenAuxiliary)  // shown with the full-screen window, in its Space; it can't make another
        zb?.target = self; zb?.action = #selector(exitSharedFullScreen)  // its green button: out of full screen, as the host's would
        guestLook(g, on: true, bare: mirrorBar(host, g))  // before its frame: from here on, none of its frame changes is held below the menu bar
        g.setFrame(host.frame, display: false)
        scheduleSessionSave()
    }
    /// A floor's title-bar views (floorBar's): its floors, top right, and its project chip, centered.
    func floorViews(_ w: NSWindow) -> (bar: NSHostingView<Floors>, chip: NSHostingView<ProjectChip>)? {
        guard let bar = w.titlebarAccessoryViewControllers.lazy.compactMap({ $0.view as? NSHostingView<Floors> }).first,
              let chip = w.standardWindowButton(.closeButton)?.superview?.subviews.lazy.compactMap({ $0 as? NSHostingView<ProjectChip> }).first
        else { return nil }
        return (bar, chip)
    }
    /// Meanwhile the host's title bar, which macOS slides in at the top edge, is the guest's: its floors, its project chip,
    /// and a close button that closes the guest as its own did. False when either has no floor bar: the guest keeps its own.
    func mirrorBar(_ host: NSWindow, _ g: NSWindow) -> Bool {
        guard let h = floorViews(host), let gv = floorViews(g), let close = host.standardWindowButton(.closeButton) else { return false }
        hostLook = (h.bar.rootView, h.chip.rootView, (close.target, close.action))
        h.bar.rootView = gv.bar.rootView; h.chip.rootView = gv.chip.rootView
        close.target = self; close.action = #selector(closeSharedGuest)
        return true
    }
    func unmirrorBar(_ host: NSWindow) {
        guard let o = hostLook else { return }
        hostLook = nil
        if let h = floorViews(host) { h.bar.rootView = o.bar; h.chip.rootView = o.chip }
        let close = host.standardWindowButton(.closeButton); close?.target = o.close.0; close?.action = o.close.1
    }
    /// Not performClose: windowShouldClose refuses a guest (closeShare does the closing), and performClose beeps at a refusal.
    @objc func closeSharedGuest() { if let g = fsShare?.guest { _ = closeShare(g) } }
    /// A guest keeps the host's frame (FloorWindow). `bare` (its floors are in the host's title bar): it looks full screen, as
    /// its host does, with no title bar of its own and its page up to the top. Off once it's out of sight (unguest): a ride
    /// takes its picture as it was.
    func guestLook(_ g: NSWindow, on: Bool, bare: Bool = false) {
        (g as? FloorWindow)?.guest = on
        g.standardWindowButton(.closeButton)?.superview?.superview?.isHidden = on && bare  // the title bar's container: dots, floors, chip
        if on && bare { g.styleMask.insert(.fullSizeContentView) } else { g.styleMask.remove(.fullSizeContentView) }  // no floor window has it of its own
    }
    /// The host made key under its guest (a click on the title bar it lends the guest): the keys go back to the guest, on screen.
    func keepGuestKey(_ w: NSWindow) {
        guard let sh = fsShare, w === sh.host, sh.guest.isVisible else { return }
        DispatchQueue.main.async { if self.fsShare?.guest === sh.guest { sh.guest.makeKey() } }
    }
    /// The guest out of the shared Space, a normal window again once it's out of sight: a ride still has to take its
    /// picture, and whoever switched floors orders it out (`stepAside`). Its frame goes back to the floors' own.
    func leaveShare() {
        guard let sh = fsShare else { return }
        fsShare = nil
        sh.host.removeChildWindow(sh.guest)  // presentWindow's: a window of its own again
        let zb = sh.guest.standardWindowButton(.zoomButton); zb?.target = sh.zoom.0; zb?.action = sh.zoom.1
        unmirrorBar(sh.host)
        restoreFrames[ObjectIdentifier(sh.guest)] = sh.frame
        if !sh.guest.isVisible { unguest(sh.guest) }
        scheduleSessionSave()
    }
    func unguest(_ w: NSWindow) {
        guard let f = restoreFrames.removeValue(forKey: ObjectIdentifier(w)) else { return }
        guestLook(w, on: false)
        w.collectionBehavior.remove(.fullScreenAuxiliary)
        w.setFrame(f, display: false)
    }
    @objc func exitSharedFullScreen() { fsShare?.host.toggleFullScreen(nil) }
    /// Ordering a full-screen window out would empty its Space: the host stays in it, under its guest.
    /// ⌃⌥M or ⌘⇧T out of sight. Over Center or the orb's terminal, the app hides (both levels, the Space kept): the
    /// full-screen one couldn't be ordered out alone. Over an L1 or a New window, the guest just leaves, as closing it does.
    func hideLevel(_ w: NSWindow) {
        if let sh = fsShare, w === sh.guest || w === sh.host {
            if sh.host === window || sh.host === termWindow { return NSApp.hide(nil) }
            leaveShare(); stepAside(sh.guest); hideFloaters(); return
        }
        if w.styleMask.contains(.fullScreen) { return NSApp.hide(nil) }
        w.orderOut(nil); hideFloaters(); scheduleSessionSave()
    }
    /// Ordering a full-screen window out would empty its Space: a host stays in it, under its guest, and any other
    /// full-screen window keeps its own (a New window's floor switch up to Center leaves a full-screen Basement be).
    func stepAside(_ w: NSWindow) {
        guard w !== fsShare?.host, !w.styleMask.contains(.fullScreen) else { return }
        w.orderOut(nil); unguest(w)
        dashStream.syncWebPausedStates()
    }
    /// The host leaves full screen under its guest: the guest's floor, which you were on, comes back as a window at the host's frame.
    func fullScreen(_ n: Notification.Name, _ w: NSWindow) {
        if n == NSWindow.willEnterFullScreenNotification { preFullScreen[ObjectIdentifier(w)] = w.frame; return }
        if n == NSWindow.didEnterFullScreenNotification {
            fsClosing = false  // a close mid-entry was ignored by AppKit: it doesn't stick
            if let pending = pendingRestoreShare, pending.host === w {
                pendingRestoreShare = nil
                joinShare(pending.guest, host: w, restoreFrame: pending.frame)
                presentWindow(pending.guest)
                syncOrbs()
            }
            pendingFSHosts.remove(ObjectIdentifier(w))
            if pendingFSHosts.isEmpty {
                if !pendingMinimize.isEmpty {
                    miniaturizePending(trackedWindows().map(\.w))
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
                        guard let self else { return }
                        if self.pendingFSHosts.isEmpty {
                            self.pendingMinimize.removeAll()
                            if self.restoringSession { self.restoringSession = false }
                            self.scheduleSessionSave()
                        }
                    }
                    return
                }
                if restoringSession { restoringSession = false }
            }
            scheduleSessionSave()
            return
        }
        if n == NSWindow.willExitFullScreenNotification {
            if let sh = fsShare, sh.host === w {  // out of the Space before it goes
                stayOn = (sh.guest, fsClosing, w)
                leaveShare(); stepAside(sh.guest)
            }
            fsClosing = false
            return
        }
        preFullScreen[ObjectIdentifier(w)] = nil
        guard let (g, closing, host) = stayOn, host === w else { return }
        stayOn = nil
        let pair = w === window || w === termWindow  // Center and the orb's terminal are one level at a time; an L1 or a New window stays up
        if closing { if pair { w.orderOut(nil) }; return }
        g.setFrame(sharedFrame(w.frame, min: g.minSize, in: w.screen?.visibleFrame), display: false)
        presentWindow(g); if pair { w.orderOut(nil) }
        syncOrbs()
    }
    /// The guest's close button. Over Center or the orb's terminal, that level goes too, out of full screen first so its
    /// Space goes with it; over an L1 or a New window, the guest just leaves (as it does off full screen).
    func closeShare(_ w: NSWindow) -> Bool {
        guard let sh = fsShare, sh.guest === w else { return false }
        hideFloaters()
        if (sh.host === window || sh.host === termWindow) && sh.host.styleMask.contains(.fullScreen) { fsClosing = true; sh.host.toggleFullScreen(nil) }
        else { leaveShare(); stepAside(w); if let l = l1Owning(w) { l.down = w === l.window } }  // a second Center's floor that's left on screen
        scheduleSessionSave()
        return true
    }
    /// A share's window closing for good (an L1, a New window), or the app quitting: the guest back to a normal window.
    func dropShare(_ w: NSWindow? = nil) {
        guard let sh = fsShare, w == nil || w === sh.host || w === sh.guest else { return }
        leaveShare(); unguest(sh.guest)
    }
    /// View › Enter Full Screen (⌃⌘F) from a guest acts on the window it's in the Space of, as its green button does:
    /// the guest itself would make a second Space.
    @objc func toggleFullScreen(_ sender: Any?) {
        if let sh = fsShare, NSApp.keyWindow === sh.guest { return sh.host.toggleFullScreen(nil) }
        NSApp.keyWindow?.toggleFullScreen(nil)
    }

    // MARK: Basement ↔ Greenlight Center: one level at a time, the orb rides between them

    /// ⌘⇧U: the Decision Queue, every gate waiting on you in one keyboard list, over Greenlight Center (the main window's).
    @objc func appQueue() {
        if Date().timeIntervalSince(lastQueue) < 0.3 { return }  // the menu and the page can both catch one ⌘⇧U: count it once
        lastQueue = Date(); greenlight.inboxOpen = false
        let away = !upstairs || !window.isVisible || !NSApp.isActive  // brought up for it: open it, never toggle it shut
        if !headedUp { ride(up: true) } else if !riding { show() }
        DispatchQueue.main.async { self.window.makeFirstResponder(self.fluid) }  // pull focus out of the native chat composer so j/k/1-9/Esc hit the queue
        fluid.callJS("window.mc && mc.queue", [away])
    }
    /// Brings `target` Center window to front (riding up for primary, stepping up from Basement for secondary) and focuses its web view.
    private func focusCenterWeb(_ target: CenterWindowController) {
        if target.isPrimary {
            if !headedUp { ride(up: true) } else if !riding { show() }
        } else if target.down {
            l1Up(target)
        } else {
            presentWindow(target.window)
        }
        DispatchQueue.main.async { target.window.makeFirstResponder(target.web) }
    }
    /// Opens the Decision Queue in Desk Round mode (from a round banner click), in `center` when provided or the main Center otherwise.
    func openRound(settled: Int = 0, slot: String = "", in center: CenterWindowController? = nil) {
        lastQueue = Date(); greenlight.inboxOpen = false
        let target = center ?? primaryCenter
        focusCenterWeb(target)
        target.web.callJS("window.mc && mc.round", [["settled": max(0, settled), "slot": slot]])
    }
    /// Opens the Decision Queue directly (never toggles shut), e.g. from a banner click or away-hours summary, in `center` or main Center.
    func openDecisionQueue(in center: CenterWindowController? = nil, selectKey: String? = nil) {
        greenlight.inboxOpen = false
        let target = center ?? primaryCenter
        focusCenterWeb(target)
        target.web.callJS("window.mc && mc.queue", selectKey.map { [true, $0] } ?? [true])
    }
    @objc func appGoUp() { goUp(in: keyCenterWindow) }
    /// ⌘⇧G in window `k`: a second Center's Basement or popped-out chat goes up to that Center; in that Center, it stays up (issue
    /// 450). Anywhere else, the main window's.
    func goUp(in k: NSWindow?) {
        let l = l1Owning(k)
        pageFloor("greenlight", of: l ?? primaryCenter)  // it names Center: never stays on Runway
        if let l { l1Up(l) } else { goUp() }
    }
    /// Up to Center, the tab you were on ringed there (followUp). `from`: the terminal page asking (default: the main window's).
    func goUp(from web: WKWebView? = nil) {
        if let l = basementOwner(termId(web)) { return l1Up(l) }  // a second Center's Basement: up to that Center (issue 450)
        if headedUp { if !riding { show() }; return }
        if !riding { followUp(web) }  // mid-ride Center is as you left it: the Basement's tab may not have followed it yet
        ride(up: true)
    }
    /// A toggle (the orb, ⌘⇧T): the other floor, or mid-ride back where it came from, neither floor following the other
    /// (the one you return to is as you left it).
    func flipFloors() {
        if riding { return ride(up: !headedUp) }
        if upstairs { followDown(); ride(up: false) } else { goUp() }
    }
    /// Where the floors are headed: mid-ride, the switch queued after it or the ride's own end (`upstairs` flips only once
    /// its snapshot is taken); else where they are. A toggle (⌘⇧T, the orb) reverses this, not the stale `upstairs`.
    var headedUp: Bool { riding ? rideNext ?? (rideTo === window) : upstairs }
    func ride(up: Bool) {
        Diag.enter("ride"); defer { Diag.leave() }
        if riding { rideNext = up; return }
        guard up != upstairs else { return }
        Diag.event("floor", ["to": up ? "upstairs" : "basement"])
        let from = orbHost, to = up ? window : termWindow
        guard from.isVisible, let scr = from.screen ?? NSScreen.main else { return up ? show() : basement() }
        hand(to, from: from)  // before the snapshots: the other level grows into this one's frame
        if termOrb.isVisible { keepAt = NSPoint(x: termOrb.frame.midX, y: termOrb.frame.midY) }  // the orb stays put on screen; syncOrbs lands it there
        guard greenlight.rideTime > 0 else { stepAside(from); hideFloaters(); return up ? show() : basement() }  // Settings → Terminal → Ride animation 0: a cut
        riding = true; rideTo = to
        let S = scr.frame, reduce = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        let c = termOrb.isVisible ? NSPoint(x: termOrb.frame.midX, y: termOrb.frame.midY) : NSPoint(x: from.frame.maxX - 44, y: from.frame.minY + 44)
        let orb = CGPoint(x: c.x - S.minX, y: S.maxY - c.y)
        func shot(_ w: NSWindow, _ img: NSImage?) -> Shot {
            Shot(img: img, band: w === window ? DS.Palette.bgChrome.ns(dark: isDark) : w.backgroundColor,
                 rect: CGRect(x: w.frame.minX - S.minX, y: S.maxY - w.frame.maxY, width: w.frame.width, height: w.frame.height), top: w.frame.height - w.contentLayoutRect.height)
        }
        let k = reduce ? 1 : greenlight.rideTime / 0.6  // every beat below is written for a 0.6s ride
        func later(_ t: Double, _ f: @escaping () -> Void) { DispatchQueue.main.asyncAfter(deadline: .now() + t * k, execute: f) }
        func at(_ t: Double, _ d: Double, _ curve: (Double) -> Animation = Animation.easeInOut, _ f: @escaping () -> Void) {
            let a = curve(d * k); later(t) { withAnimation(a, f) }
        }
        snap(from) { [self] img in
            let s = RideState(); s.tone = up ? 0 : 1; s.faceUp = up
            let p = NSPanel(contentRect: S, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
            p.isOpaque = false; p.backgroundColor = .clear; p.hasShadow = false; p.ignoresMouseEvents = true; p.level = .floating
            p.collectionBehavior = [.fullScreenAuxiliary, .transient]  // a full-screen level's ride plays in its Space
            p.contentView = NSHostingView(rootView: RideView(up: up, from: shot(from, img), orb: orb, face: !greenlight.orbsHidden, s: s))
            p.setFrame(S, display: true); p.orderFrontRegardless(); rideWin = p
            hideFloaters()
            termWindow.parent?.removeChildWindow(termWindow)
            // the other level comes up behind the overlay, all but invisible, so it's drawn by the time it grows
            to.alphaValue = 0.01
            DispatchQueue.main.async { [self] in stepAside(from); if up { show() } else { basement() } }  // once the picture covers it
            // one smooth stroke each way, no stops: in to the orb (0.3s), the orb flips, out of it (0.3s)
            if reduce { at(0, 0.2) { s.from.a = 0; s.veil = 0.92 } } else {  // Reduce Motion: a crossfade
                at(0, 0.3, Animation.easeIn) { s.from = Squash(sx: 0.02, sy: 0.02, r: 300, a: 0) }
                at(0, 0.3) { s.veil = 0.92 }
                at(0.14, 0.09, Animation.easeIn) { s.flip = 90 }; at(0.23, 0) { s.faceUp = !up; s.flip = -90 }; at(0.24, 0.1, Animation.easeOut) { s.flip = 0 }  // a coin flip to the other face
            }
            if reduce { at(0.23, 0) { s.faceUp = !up } }
            at(0, 0.3) { s.tone = up ? 1 : 0 }  // the backdrop is the new level's color before that level grows
            DispatchQueue.main.asyncAfter(deadline: .now() + max(0.3 * k, 0.1)) { [self] in  // ponytail: a 0.1s floor so a very short ride doesn't snap the level before it's drawn
                whenPainted(to.contentView as? WKWebView, within: 1.5) { [self] in snap(to) { [self] img in
                    s.toShot = shot(to, img)
                    if reduce { s.to = Squash(a: 0); at(0, 0.2) { s.to.a = 1; s.veil = 0 } } else {
                        at(0, 0.3, Animation.easeOut) { s.to = Squash() }
                    }
                    // the backdrop lifts only once the level is in place, so what's behind the app never shows through mid-ride
                    later(reduce ? 0.22 : 0.3) { to.alphaValue = 1; if !reduce { at(0, 0.18) { s.veil = 0 } } }
                    later(reduce ? 0.22 : 0.5) { [self] in
                        rideWin?.orderOut(nil); rideWin = nil; riding = false; rideTo = nil
                        keepAt = c; syncOrbs()  // the orb lands where you clicked it
                        if let n = rideNext { rideNext = nil; ride(up: n) }  // a no-op when it's where you already are
                    }
                } }
            }
        }
    }
    /// A window's content as a picture: its views as drawn, each web view's own snapshot over its spot (they draw out of process).
    func snap(_ w: NSWindow, _ done: @escaping (NSImage?) -> Void) {
        guard let v = w.contentView, v.bounds.width > 0, let rep = v.bitmapImageRepForCachingDisplay(in: v.bounds) else { return done(nil) }
        v.cacheDisplay(in: v.bounds, to: rep)
        let base = NSImage(size: v.bounds.size); base.addRepresentation(rep)
        let webs = (allCenters.compactMap(\.loadedWeb) + termWebs + allCenters.map(\.core).filter(\.canvas.has).map(\.canvas.web))  // the chats' canvases too (#208)
            .filter { $0.window === w && !$0.isHiddenOrHasHiddenAncestor }
        var parts = [(NSImage, NSRect)](), left = webs.count
        func finish() {
            let over = [inboxHost].filter { $0.window === w && !$0.isHiddenOrHasHiddenAncestor }.compactMap { o -> (NSImage, NSRect)? in  // over the web views, as on screen
                guard let rep = o.bitmapImageRepForCachingDisplay(in: o.bounds) else { return nil }
                o.cacheDisplay(in: o.bounds, to: rep); let i = NSImage(size: o.bounds.size); i.addRepresentation(rep)
                return (i, o.convert(o.bounds, to: v))
            }
            done(NSImage(size: v.bounds.size, flipped: v.isFlipped) { _ in
                for (i, r) in [(base, v.bounds)] + parts + over { i.draw(in: r, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil) }
                return true
            })
        }
        if webs.isEmpty { return finish() }
        for web in webs {
            let r = web.convert(web.bounds, to: v)
            web.takeSnapshot(with: nil) { img, _ in if let img { parts.append((img, r)) }; left -= 1; if left == 0 { finish() } }
        }
    }
}
