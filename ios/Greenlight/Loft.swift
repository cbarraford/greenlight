import SwiftUI

/// Home: the questions waiting for you, answered in one tap.
struct Loft: View {
    @Environment(Store.self) private var store
    @Binding var path: [Screen]
    let pair: () -> Void

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if let err = store.vaultError, store.hosts.isEmpty {
                    VaultTrouble(error: err)
                } else if store.hosts.isEmpty {
                    Welcome(pair: pair)
                } else {
                    content
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
            .padding(.bottom, DS.Space.s32)
        }
        .safeAreaInset(edge: .top, spacing: 0) { Color.clear.frame(height: 0).background(Color.canvas) }  // what scrolls up doesn't run under the clock
        .background(Color.canvas)
        .refreshable { await store.refresh() }
        .toolbarTitleDisplayMode(.inline)
    }

    @AppStorage(Projects.key) private var saved = ""
    @ViewBuilder private var content: some View {
        let project = store.project(saved), all = store.asked
        let asked = all.filter { Projects.shows($0.q.project, in: project) }, more = all.count - asked.count
        HStack(alignment: .top, spacing: DS.Space.s8) {
            heading(asked.count, project).frame(maxWidth: .infinity, alignment: .leading)
            Button { path.append(.hosts) } label: { Image(ds: "server", size: 20).foregroundStyle(Color.ink).frame(width: 44, height: 44).contentShape(.rect) }
                .buttonStyle(.plain).accessibilityLabel("Hosts").padding(.trailing, -DS.Space.s12).padding(.top, -DS.Space.s8)
        }
        .padding(.bottom, DS.Space.s4)
        Projects()
        if let done = store.done { Done(notice: done) }
        Troubles(pair: pair)
        ForEach(store.held) { NotSent(held: $0) }
        if store.loading && asked.isEmpty {
            ForEach(0..<2, id: \.self) { _ in Skeleton() }
        }
        ForEach(asked) { a in QuestionCard(asked: a) { path.append(.answer(a.id)) } }
        if more > 0 { Button("\(Question.count(more)) in other projects") { saved = "" }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12) }
        Goals(project: project) { path.append(.space($0)) }
    }

    private func heading(_ n: Int, _ project: String) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            Text(title(n, project)).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink)
                .accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
            if let at = store.asOf {
                Text(store.offline ? "Showing what \(store.hosts.count == 1 ? "it" : "they") knew \(ago(at))" : store.loading ? "This is from \(ago(at)). Checking now." : "Some of this is from \(ago(at))")
                    .type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            } else if let driving = driving(project) { Text(driving).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted) }
        }
    }

    private func driving(_ project: String) -> String? {
        let goals = store.goals.filter { Projects.shows($0.projects, in: project) }, n = goals.count { $0.driven > 0 }
        guard n > 0 else { return nil }
        let zones = Set(store.hosts.compactMap { $0.loft?.confidence })
        let zone = zones.count == 1 ? zones.first.map { ", " + ($0 == "yolo" ? "YOLO" : $0.capitalized) } ?? "" : ""  // set on the Mac
        return (n == goals.count ? "Chief is driving \(n == 1 ? "your goal" : "all \(n) goals")" : "Chief is driving \(n) of \(goals.count) goals") + zone
    }

    private func title(_ n: Int, _ project: String) -> String {
        if store.offline { return store.hosts.count == 1 ? "Can't reach your host" : "Can't reach your hosts" }
        if n > 0 { return Question.count(n) }
        if store.loading, store.hosts.contains(where: { $0.updated == nil }) { return "Checking your hosts" }
        if store.hosts.allSatisfy({ $0.trouble == .unpaired }) { return store.hosts.count == 1 ? "Pair your host again" : "Pair your hosts again" }
        if store.hosts.contains(where: { $0.trouble != nil }) { return store.hosts.contains { $0.trouble == nil } ? "No questions from the rest" : "Can't read your host\(store.hosts.count == 1 ? "" : "s")" }
        let goals = store.goals.filter { Projects.shows($0.projects, in: project) }
        let move = goals.count { $0.kind == .move }, off = goals.count { $0.kind == .off }
        if move > 0 { return move == 1 ? "One goal ready for you" : "\(move) goals ready for you" }
        if off > 0 { return off == 1 ? "One goal off track" : "\(off) goals off track" }
        return "Nothing needs you"
    }
}

private struct Welcome: View {
    let pair: () -> Void
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            Text("Pair your first host").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text("Greenlight shows what your agents are waiting for and sends them your answers. It talks to your own computer over Tailscale.")
                .type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            Button("Pair a host…", action: pair).buttonStyle(.ds(.primary)).padding(.top, DS.Space.s8)
        }
        .padding(.top, DS.Space.s48)
    }
}

private struct VaultTrouble: View {
    @Environment(Store.self) private var store
    let error: Vault.LoadError
    @State private var confirmingReset = false
    @State private var resetFailed = false

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            Text("Couldn't read saved hosts").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text(error.message).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            if resetFailed {
                Note(words: "Your iPhone couldn't clear the saved pairings. Try again.")
            }
            if error == .unavailable {
                Button("Try again") {
                    if store.reloadVault() { Task { await store.refresh() } }
                }.buttonStyle(.ds(.primary)).padding(.top, DS.Space.s8)
            } else {
                Button("Reset saved pairings…") { confirmingReset = true }
                    .buttonStyle(.ds(.danger)).padding(.top, DS.Space.s8)
            }
        }
        .padding(.top, DS.Space.s48)
        .confirmationDialog("Reset saved pairings?", isPresented: $confirmingReset, titleVisibility: .visible) {
            Button("Reset", role: .destructive) { resetFailed = !store.resetVault() }
        } message: { Text("This clears the unreadable pairing data on this iPhone so you can pair your hosts again.") }
    }
}

private struct Done: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    let notice: Store.Notice
    var body: some View {
        HStack(spacing: DS.Space.s8) {
            Icon("check").foregroundStyle(Color.goInk)
            Text(notice.words).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink)
        }
        .accessibilityElement(children: .combine)
        .task(id: phase == .active ? notice.id : nil) {
            guard phase == .active else { return }  // an answer can be sent while the app is in the background
            AccessibilityNotification.Announcement(notice.words).post()
            try? await Task.sleep(for: .seconds(6))
            if !Task.isCancelled && store.done?.id == notice.id { store.done = nil }
        }
    }
}

/// Each host that isn't answering. With Tailscale off that's one thing to put right, not one for each host.
struct Troubles: View {
    @Environment(Store.self) private var store
    let pair: () -> Void
    var body: some View {
        let off = store.hosts.contains { $0.trouble == .unreachable } && !Tailscale.on
        if off { TailscaleOff() }
        ForEach(store.hosts) { h in
            if let t = h.trouble, !(off && t == .unreachable) { TroubleRow(host: h, trouble: t, from: h.updated, pair: pair) }
        }
    }
}

private struct TailscaleOff: View {
    @Environment(Store.self) private var store
    @Environment(\.openURL) private var open
    @Environment(\.dynamicTypeSize) private var size

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Label { Text("Tailscale is off on this iPhone").type(DS.TypeRole.titleSm) } icon: { Icon("alert") }.foregroundStyle(Color.ink)
            Text("Your agents are still working. Turn Tailscale on to see what's new and send answers.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            let buttons = size.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s8)) : AnyLayout(HStackLayout(spacing: DS.Space.s8))
            buttons {
                Button("Open Tailscale") {
                    open(URL(string: "tailscale://")!) { opened in
                        if !opened { open(URL(string: "https://apps.apple.com/app/tailscale/id1470499037")!) }  // it isn't installed
                    }
                }
                .buttonStyle(.ds(.primary))
                Button("Try again") { Task { await store.refresh() } }.buttonStyle(.ds(.secondary))
            }
        }
        .card()
    }
}

/// An answer waiting for its host.
struct NotSent: View {
    @Environment(Store.self) private var store
    let held: Held

    var body: some View {
        let going = store.sending[held.id] != nil
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Icon("waiting", 12)
                Text(going ? "Sending your answer" : "Not sent yet").type(DS.TypeRole.bodyCopy, 500)
            }
            .foregroundStyle(Color.muted)
            Text(held.q.question).type(DS.TypeRole.title).foregroundStyle(Color.ink)
            Text("Your answer: \(held.answer). It sends when you're back, if the question is still open.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Take it back") {
                store.takeBack(held)
                store.done = .init(words: "Taken back. If it had reached your host after all, it still counts.")
            }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12).disabled(going)
                .accessibilityLabel("Take back your answer to \(held.q.question)")
        }
        .card()
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("held")
    }
}

/// Why a screen can't be brought up to date: what the host said, else that it isn't answering.
struct Problem: View {
    let host: Store.HostState, trouble: Trouble, from: Date?, pair: () -> Void
    var body: some View {
        if case .refused(let why) = trouble { Note(words: why) } else { TroubleRow(host: host, trouble: trouble, from: from, pair: pair) }
    }
}

/// A host that isn't answering, and what to do about it.
struct TroubleRow: View {
    @Environment(Store.self) private var store
    let host: Store.HostState, trouble: Trouble, from: Date?, pair: () -> Void  // from: when what's shown was last known to be right

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Label { Text(head).type(DS.TypeRole.titleSm) } icon: { Icon("alert") }.foregroundStyle(Color.ink)
            Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            if trouble == .unpaired {
                Button("Pair again…", action: pair).buttonStyle(.ds(.secondary))
            } else {
                Button("Try again") { Task { await store.refresh() } }.buttonStyle(.ds(.secondary))
            }
        }
        .card()
    }

    private var head: String {
        switch trouble {
        case .unreachable: "Can't reach \(host.host.name)"
        case .notRunning: "Greenlight isn't running on \(host.host.name)"
        case .unpaired: "\(host.host.name) no longer knows this iPhone"
        case .refused: "\(host.host.name) turned this iPhone away"
        }
    }

    private var detail: String {
        let suffix = from.map { " Showing what it knew \(ago($0))." } ?? ""
        return switch trouble {
        case .unreachable: "Check that Tailscale is on here and on the host." + suffix
        case .notRunning: "On the host, run phone_api.py check to see what's missing." + suffix
        case .unpaired: "It was taken off on the host."
        case .refused(let why): why
        }
    }
}

struct Skeleton: View {
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            ForEach([0.45, 0.9, 0.7], id: \.self) { w in
                Rectangle().fill(Color.sunken).frame(height: DS.Space.s16).containerRelativeFrame(.horizontal) { full, _ in full * w * 0.85 }
            }
        }
        .card()
        .accessibilityLabel("Loading")
    }
}

struct QuestionCard: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var textSize
    let asked: Store.Asked
    let details: () -> Void

    var body: some View {
        let q = asked.q, open = q.options.filter { $0.held == nil }
        let naming = q.kind == "goal"  // "what's this workspace for?"
        let showAnswer = naming ? false : open.isEmpty ? q.typed_held == nil : open.count < q.options.count || open.count > 3  // never half the choices (DESIGN.md §10.19a)
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            About(asked: asked)
            Text(q.question).type(DS.TypeRole.title).foregroundStyle(Color.ink).lineLimit(textSize.isAccessibilitySize ? nil : 6)
            if let s = q.suggest, open.contains(where: { $0.label == s.choice }) { Text(s.words).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
            if let note = store.notes[asked.id] { Note(words: note) }
            if open.isEmpty, q.typed_held != nil {
                Text(q.options.first?.held ?? "This one is answered on your Mac.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            } else if showAnswer {
                Button("Answer…", action: details).buttonStyle(.ds(.secondary)).accessibilityLabel("Answer \(q.question)")
            } else {
                if naming { Button("Set a goal…", action: details).buttonStyle(.ds(.secondary)) }
                ViewThatFits(in: .horizontal) {  // side by side when every answer fits on one line
                    HStack(spacing: DS.Space.s8) { answers(open, lines: 1) }
                    VStack(spacing: DS.Space.s8) { answers(open, lines: nil) }
                }
            }
            if !showAnswer, !naming {
                Button("Details…", action: details).buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12).padding(.vertical, -DS.Space.s8)
                    .accessibilityLabel("Details for \(q.question)")
            }
        }
        .card()
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("question")
    }

    @ViewBuilder private func answers(_ options: [Question.Option], lines: Int?) -> some View {
        let going = store.sending[asked.id]?.text, stale = store.isStale(asked)
        ForEach(options, id: \.self) { o in
            Button { Task { await store.answer(asked, o.label) } } label: {
                HStack(spacing: DS.Space.s8) {
                    if going == o.label { ProgressView() }
                    Text(o.label).lineLimit(lines).fixedSize(horizontal: lines == 1, vertical: true)
                }
            }
            .buttonStyle(.ds(.secondary))
            .accessibilityHint(o.does)
        }
        .disabled(going != nil || stale)
    }
}

/// The amber line above a question: what it holds up, and where.
struct About: View {
    @Environment(Store.self) private var store
    let asked: Store.Asked
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Icon("needs-fill", 12)
            Text(words).type(DS.TypeRole.bodyCopy, 500).lineLimit(2)
        }
        .foregroundStyle(Color.needs)
        .accessibilityElement(children: .combine)
    }
    private var words: String {
        store.hosts.count > 1 ? "\(store.headline(asked)), on \(asked.host.name)" : store.headline(asked)
    }
}

/// Why the last answer wasn't recorded.
struct Note: View {
    let words: String
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Icon("alert", 12)
            Text(words).type(DS.TypeRole.bodyCopy)
        }
        .foregroundStyle(Color.ink)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("note")
        .onChange(of: words, initial: true) { AccessibilityNotification.Announcement(words).post() }
    }
}
