import SwiftUI

/// Settings › Autonomy › Full send answers: how sure Full send's question writer must be before it gives its recommended answer
/// for you (asks.bar), per scope. autonomy.py on the host owns the entries (`autonomy.json`'s `written_bar`); this reads its report.
enum FullSendBar {
    /// The bar picker's choices, strictest first. 0.9 is asks.SURE, the default.
    static let choices: [(title: String, min: Double)] = [("Ask me always", 1.0), ("Strict", 0.9), ("Balanced", 0.8), ("Lenient", 0.7)]
    static let newMin = 0.8  // a new entry starts Balanced

    /// The (?) popover, one paragraph each: what the bar is, what it never covers, how often, the log, and where it's set.
    static func help(host: String) -> [(title: String, text: String)] {
        [("What the bar is", "How sure the question's writer must be before Full send gives an answer that sends an agent (tell it, fix, "
          + "verify) for you. Below the bar, it asks you. A question's own options keep the default, 0.9."),
         ("Never covered", "At any setting: sign-offs, held merges, goals, accepting a failed check, overriding a block, discarding work, "
          + "and answers that run destructive commands. Those always come to you."),
         ("How often", "It answers at most once per commit and step; the next question is yours."),
         ("Undo", "Every answer it gives is in the workspace's Full send log, with an Undo."),
         ("Scope", "Add a bar for one repo or one kind of question; the first one that matches wins. It's stored in autonomy.json on \(host), "
          + "where this command sets it too:")]
    }
    static let command = "autonomy.py set --written-bar …"

    /// 0.7, 0.75, 1.0, and a hand-set 0.9995 as it is (never rounded onto a choice it isn't): one place at least, four at most.
    static func num(_ x: Double) -> String {
        var t = String(format: "%.4f", x)
        while t.hasSuffix("0") && !t.hasSuffix(".0") { t.removeLast() }
        return t
    }

    /// The picker's title for a bar; a hand-set value between the choices keeps its number.
    static func title(_ m: Double) -> String { choices.first { $0.min == m }.map { "\($0.title) (\(num(m)))" } ?? "Custom (\(num(m)))" }

    /// A kind as people say it: the Autonomy and delivery titles, else its words ("ci-green" → "CI green").
    static func kindTitle(_ k: String) -> String {
        if let t = SettingsView.kindTitle[k] ?? SettingsView.deliveryTitle[k] { return t }
        let words = k.split(separator: "-").map { w in ["ci", "mr", "pr"].contains(w) ? w.uppercased() : String(w) }.joined(separator: " ")
        return words.prefix(1).uppercased() + words.dropFirst()
    }

    /// "octo/app · Agent waiting, CI green", "All repos · All questions"; answers when it names them.
    static func scope(_ b: AutonomyReport.Bar) -> String {
        let kinds = b.kinds.map { $0.map(kindTitle).joined(separator: ", ") } ?? "All questions"
        let answers = b.answers.map { " · \($0.joined(separator: ", ")) answers" } ?? ""
        return "\(b.repo ?? "All repos") · \(kinds)\(answers)"
    }

    /// Its evidence in plain words: "At 0.7–0.9 you took its pick 54 of 58 times."
    static func evidence(_ e: AutonomyReport.Evidence?) -> String {
        guard let e else { return "" }
        let band = e.hi >= 1 ? "\(num(e.lo)) and up" : "\(num(e.lo))–\(num(e.hi))"
        return e.n == 0 ? "No answers of yours at \(band) yet." : "At \(band) you took its pick \(e.took) of \(e.n) \(e.n == 1 ? "time" : "times")."
    }

    /// autonomy.py set's arguments for this scope at `min` ("off" removes it).
    static func args(_ b: AutonomyReport.Bar, _ min: String) -> [String] {
        ["--written-bar", min] + (b.repo.map { ["--repo", $0] } ?? []) + (b.kinds.map { ["--kinds", $0.joined(separator: ",")] } ?? [])
            + (b.answers.map { ["--answers", $0.joined(separator: ",")] } ?? [])
    }
}

extension SettingsView {
    /// The box: a header with its (?) popover, one row per entry (scope, evidence, bar picker, remove), the default, and an add row.
    @ViewBuilder func fullSendBarBox(_ r: AutonomyReport, _ bars: [AutonomyReport.Bar]) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {  // sectionHeader's, with the (?) beside the title
                HStack(spacing: DS.Space.s4) {
                    Text("Full send answers").font(ds(DS.TypeRole.strong)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                    barHelpButton
                }
                note("Full send answers for you when its writer is at least this sure of an answer that sends an agent. Below the bar, it asks you.").frame(maxWidth: 420, alignment: .leading)
            }
            box {
                ForEach(bars) { b in
                    row(FullSendBar.scope(b), FullSendBar.evidence(b.evidence)) {
                        barPicker(FullSendBar.scope(b), b.min) { c.setAutonomy(FullSendBar.args(b, FullSendBar.num($0))) }
                        Button { c.setAutonomy(FullSendBar.args(b, "off")) } label: {
                            Image(ds: "trash", size: iconSize(DS.TypeRole.body.size)).foregroundColor(sub)
                                .frame(width: DS.Layout.controlHeightMd, height: DS.Layout.controlHeightMd).contentShape(Rectangle())
                        }.buttonStyle(.plain).help("Remove this bar").accessibilityLabel("Remove the bar for \(FullSendBar.scope(b))")
                    }
                }
                let sure = r.barDefault ?? 0.9
                row(bars.isEmpty ? "Default: \(FullSendBar.num(sure)), everything else" : "Everything else",
                    [bars.isEmpty ? nil : "Answers no bar above covers.", FullSendBar.evidence(r.barDefaultEvidence)].compactMap { $0 }.joined(separator: " ")) {
                    Label { Text(FullSendBar.title(sure)) } icon: { Image(ds: "lock") }.font(ds(DS.TypeRole.body)).foregroundColor(sub)
                }
                barAddRow(r, bars)
            }
            if let n = r.barIgnored, n > 0 {
                note("\(n == 1 ? "One entry" : "\(n) entries") in autonomy.json on \(hostLabel) \(n == 1 ? "isn't" : "aren't") a bar Full send can use, so \(n == 1 ? "it's" : "they're") ignored.")
            }
        }
    }

    var barHelpButton: some View {
        Button { c.barHelpOpen.toggle() } label: {
            Image(ds: "question", size: iconSize(DS.TypeRole.body.size)).foregroundColor(sub)
                .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm).contentShape(Rectangle())
        }.buttonStyle(.plain).help("About Full send answers").accessibilityLabel("About Full send answers")
            .popover(isPresented: $c.barHelpOpen, arrowEdge: .bottom) {
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Text("Full send answers").font(ds(DS.TypeRole.strong)).foregroundColor(fg)
                    ForEach(FullSendBar.help(host: hostLabel), id: \.title) { p in
                        VStack(alignment: .leading, spacing: DS.Space.s2) {
                            Text(p.title).font(ds(DS.TypeRole.label)).foregroundColor(sub)
                            Text(p.text).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    Text(FullSendBar.command).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).foregroundColor(fg).lineLimit(1)
                        .textSelection(.enabled)
                }.frame(width: 320 - 2 * DS.Space.s12, alignment: .leading).padding(DS.Space.s12)  // §10.13: 320 wide with its padding
                    .presentationBackground(Color(DS.Palette.bgRaised, dark: isDark))
            }
    }

    /// The bar's pop-up: the four choices, and a hand-set value as its own item so the picker never shows blank.
    func barPicker(_ label: String, _ current: Double, _ set: @escaping (Double) -> Void) -> some View {
        let custom = FullSendBar.choices.contains { $0.min == current } ? nil : current  // exact: 0.9995 is its own item, not Ask me always
        return Picker("Bar for \(label)", selection: Binding(get: { current }, set: { if $0 != current { set($0) } })) {
            ForEach(FullSendBar.choices, id: \.min) { Text(FullSendBar.title($0.min)).tag($0.min) }
            if let custom { Text(FullSendBar.title(custom)).tag(custom) }
        }.labelsHidden().fixedSize()
    }

    /// Add a bar: a repo (or all) and a kind (or all), at Balanced. A scope that already has a bar can't be added twice.
    @ViewBuilder func barAddRow(_ r: AutonomyReport, _ bars: [AutonomyReport.Bar]) -> some View {
        let repo = c.barDraftRepo, kind = c.barDraftKind
        let draft = AutonomyReport.Bar(repo: repo.isEmpty ? nil : repo, kinds: kind.isEmpty ? nil : [kind], answers: nil, min: FullSendBar.newMin, evidence: nil)
        let taken = bars.contains { $0.id == draft.id }
        row("Add a bar", taken ? "Pick a repo or a kind of question that has no bar yet." : "Starts at Balanced (0.8).") {
            Picker("Repo for a new bar", selection: $c.barDraftRepo) {
                Text("All repos").tag("")
                ForEach((r.barRepos ?? []) + (repo.isEmpty || (r.barRepos ?? []).contains(repo) ? [] : [repo]), id: \.self) { Text($0).tag($0) }
            }.labelsHidden().fixedSize()
            Picker("Questions for a new bar", selection: $c.barDraftKind) {
                Text("All questions").tag("")
                ForEach(r.barKinds ?? [], id: \.self) { Text(FullSendBar.kindTitle($0)).tag($0) }
            }.labelsHidden().fixedSize()
            Button("Add") { c.setAutonomy(FullSendBar.args(draft, FullSendBar.num(FullSendBar.newMin))) }.disabled(taken)
        }
    }
}
