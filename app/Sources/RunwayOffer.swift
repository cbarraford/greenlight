import SwiftUI

/// Work Chief offers to take to the Runway: the page picks it (dashboard.html, offerSync), this card shows it in the chat (§10.17).
struct RunwayOffer: Identifiable, Equatable {
    let id: String, name: String, word: String  // the page's key for the workspace, its name, and where it has got to
    var on = true  // false: you kept it back before, so it starts unticked

    init?(_ d: [String: Any]) {
        guard let k = d["key"] as? String, let n = d["name"] as? String, isValidWorkspaceName(n) else { return nil }
        id = k; name = n; word = String((d["word"] as? String ?? "").prefix(40)); on = d["on"] as? Bool ?? true
    }
}

/// "send …" typed in the chat: the page reads the rest, and what it can't match goes to Chief as any message does.
func sendWords(_ t: String) -> Bool {
    t.count <= 300 && !t.contains("\n") && t.range(of: #"^\s*send\s+\S"#, options: [.regularExpression, .caseInsensitive]) != nil
}

extension Core {
    /// The page's list. Ticks you changed stay as you left them.
    func offered(_ items: [RunwayOffer]) {
        let kept = Set(offer.filter { !$0.on }.map(\.id))  // the page's word is news only when it changes: your ticks stand otherwise, also for one that leaves the card a while
        offerOff = items.isEmpty ? [] : offerOff.union(items.filter { !$0.on && !kept.contains($0.id) }.map(\.id))
        if offer != items { offer = items }
        if !items.isEmpty { board?()?.offerPick(offerPicked) }
    }
    var offerShows: Bool { !offer.isEmpty && run == nil && queue.isEmpty }  // never under a live run: it would push its steps out of sight
    var offerPicked: [String] { offer.map(\.id).filter { !offerOff.contains($0) } }
    func offerTick(_ id: String, _ on: Bool) {
        if on { offerOff.remove(id) } else { offerOff.insert(id) }
        board?()?.offerPick(offerPicked)  // its outline on the board
    }
    func offerSend() {
        let id = UUID().uuidString, keys = offerPicked, originTab = activeTabID, originHost = chatHost
        guard !keys.isEmpty, !offerAsking, let b = board?() else { return }  // a double-click's second would find them gone already
        offerAsking = true
        b.offerSend(keys, id: id, shown: offer.map(\.id)) { [weak self] said in
            guard let self else { return }
            self.offerAsking = false
            guard let said else { return }
            let m = Msg(.greenlight, said)
            self.offerSaid[id] = m.id
            self.runwaySendTab[id] = (originTab, originHost)
            self.appendTabMsg(m, tab: originTab, origin: originHost)
        }
    }
    /// Undo on the board's toast. An offer comes back as its card, so its reply goes; what you typed stays, with a line under it.
    func sentBack(_ id: String) {
        let loc = runwaySendTab.removeValue(forKey: id)
        if let m = offerSaid.removeValue(forKey: id) {
            if let loc, !isActiveTab(loc.tab, on: loc.origin) {
                if let bg = tabStates[tabStateKey(loc.tab, on: loc.origin)] {
                    bg.msgs.removeAll { $0.id == m }
                    if !closed && tabExists(loc.tab, on: loc.origin) {
                        saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: loc.tab, on: loc.origin))
                    }
                    tabsRev &+= 1
                }
            } else {
                msgs.removeAll { $0.id == m }
            }
        } else if let loc, tabExists(loc.tab, on: loc.origin) {
            appendTabMsg(Msg(.note, "Undone: back on the board."), tab: loc.tab, origin: loc.origin)
        } else {
            msgs.append(Msg(.note, "Undone: back on the board."))
        }
    }

    /// As you type "send …", what it names stays lit on the board.
    func matchSend() {
        let on = sendWords(input)
        guard on || sendLit else { return }
        sendLit = on; board?()?.sendMatch(on ? input : "")
    }
    /// It's one of the open question's own choices, so it answers that. Any other "send …" does what the lit board shows.
    func answersOpen(_ t: String) -> Bool { openChatQuestion.flatMap { pickedOption($0.options, t) } != nil }
    /// Return on "send …": the page sends what it names, with no Chief turn. True: it has the message, and hands it to Chief if it can't.
    func sendSaid(_ raw: String) -> Bool {
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard sendWords(t), files.isEmpty, !answersOpen(t), attached.allSatisfy(\.sent), let b = board?() else { return false }
        guard sendAsking == nil else { return true }  // a second Return while the page reads the first
        let id = UUID().uuidString, by = Date().addingTimeInterval(2)
        newerMessage()  // whoever ends up reading it
        sendAsking = id; sendOpen = openChatQuestion?.id; sendRaw = raw
        b.sendSay(t, id: id, by: by) { [weak self] in self?.sendRead(raw, id, $0) }
        // a page that hangs doesn't hold the message, and won't start on it after `by`. One that started just before gets the half second
        // to answer, timed from here: after a stall of the app's own, both would be due and its answer has to come first, or it goes twice
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in self?.sendRead(raw, id, nil) } }
        return true
    }
    /// The page's answer to it, once: what Chief says, or nil and it's Chief's to read. It goes as it was at Return, whatever the composer has now.
    func sendRead(_ raw: String, _ id: String, _ said: String?) {
        guard sendAsking == id else { return }
        let same = openChatQuestion?.id == sendOpen; sendAsking = nil; sendOpen = nil
        guard let said else { return submitNow(raw, [], answers: same) }
        runwaySendTab[id] = (activeTabID, chatHost)
        took(raw)
        msgs.append(Msg(.you, raw.trimmingCharacters(in: .whitespacesAndNewlines))); msgs.append(Msg(.greenlight, said))
    }
}

struct OfferCard: View, Looked {
    @ObservedObject var c: Core

    var body: some View {
        let n = c.offerPicked.count, r = RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.md)
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(c.offer.count == 1 ? "This needs nothing from you" : "These need nothing from you").font(ui(DS.TypeRole.titleSm)).foregroundColor(fg)
                Text(c.offer.count == 1 ? "I can take it to the Runway from here." : "I can take them to the Runway from here.").font(ui(DS.TypeRole.body)).foregroundColor(dim)
            }
            if c.offer.count > 6 { ScrollView { rows }.frame(height: 6.5 * DS.Space.s32) } else { rows }  // half a row shows there's more
            HStack(spacing: DS.Space.s8) {
                Button { c.offerSend() } label: { face(n == 0 ? "Send" : "Send \(n)", primary: true, off: n == 0) }
                    .buttonStyle(.plain).disabled(n == 0).accessibilityLabel(n == 0 ? "Send" : "Send \(n) to the Runway").background(UITestTag(id: "offer:send"))
                Button { c.board?()?.offerNo(c.offer.map(\.id)) } label: { face("Not now", primary: false, off: false) }.buttonStyle(.plain).background(UITestTag(id: "offer:no"))
            }
        }
        .padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading)
        .background(r.fill(mono ? .clear : card).overlay(r.strokeBorder(edge)))
        .accessibilityElement(children: .contain).accessibilityLabel("Chief’s offer")
    }

    var rows: some View {
        VStack(spacing: 0) {
            ForEach(c.offer) { o in
                Toggle(isOn: Binding(get: { !c.offerOff.contains(o.id) }, set: { c.offerTick(o.id, $0) })) {
                    HStack(spacing: DS.Space.s8) {
                        Text(o.name).font(ui(DS.TypeRole.body)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                        Spacer(minLength: DS.Space.s8)
                        Text(o.word).font(ui(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(1).fixedSize()
                    }.contentShape(Rectangle())
                }.toggleStyle(.checkbox).frame(minHeight: DS.Space.s32).background(UITestTag(id: "offer:\(o.name)"))
            }
        }
    }

    func face(_ t: String, primary: Bool, off: Bool) -> some View {
        let r = RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm), p = primary && !off
        return Text(t).font(ui(DS.TypeRole.label).monospacedDigit()).foregroundColor(off ? faint : p ? (mono ? page : onAccent) : fg)
            .padding(.horizontal, DS.Space.s12).frame(minHeight: DS.Layout.controlHeightMd)
            .background(r.fill(p ? (mono ? fg : accent) : mono ? .clear : bg)).overlay(r.strokeBorder(p ? .clear : edge)).contentShape(r)
    }
}
