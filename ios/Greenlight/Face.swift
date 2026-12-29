import AppIntents
import LocalAuthentication
import SwiftUI
import WidgetKit

/// Whether this iPhone has a passcode set: answering from a notification or a widget requires one.
enum Passcode {
    static let missing = "This iPhone has no passcode. Set one in Settings › Face ID & Passcode, then come back."

    static var refusal: String? {
        #if DEBUG
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "-lock"), args.count > i + 1 {
            return args[i + 1].hasSuffix("none") ? missing : nil
        }
        #endif
        var error: NSError?
        return LAContext().canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) ? nil : refusal(for: error)
    }

    static func refusal(for trouble: NSError?) -> String? {
        trouble?.code == LAError.passcodeNotSet.rawValue ? missing : nil
    }
}

/// What the widget knows: how many answers are needed, and the longest-waiting question.
struct Glance: Codable, Hashable, Sendable {
    /// One host's part of it, kept for when that host isn't answering.
    struct Known: Codable, Hashable, Sendable {
        var count: Int, about: String?, asked: Double, at: Date
        var hostName: String?
        var oldest: Question?
    }

    /// The longest-waiting open question across paired hosts, for the medium widget and tap link.
    struct Pick: Codable, Hashable, Sendable {
        let device: String
        let hostName: String
        let question: Question
        let reachable: Bool  // false when its host didn't answer this refresh: show "As of" and no working buttons
    }

    /// The outcome of pressing an answer button in the widget, shown briefly before moving on.
    struct Feedback: Codable, Hashable, Sendable {
        enum Tone: String, Codable, Hashable, Sendable { case sent, note }
        let tone: Tone
        let words: String
        let at: Date
        let until: Date
        func active(at now: Date = .now) -> Bool { now < until }
    }

    /// Saved after an interactive answer button runs so the immediate timeline reload shows its outcome and transitions cleanly.
    struct Reply: Codable, Hashable, Sendable {
        let feedback: Feedback
        let glance: Glance?
        let at: Date
    }

    static let defaultKnownFile = URL.cachesDirectory.appending(path: "known.json")
    static let defaultReplyFile = URL.cachesDirectory.appending(path: "reply.json")

    var paired = true
    var count: Int?     // nil: no host has ever answered
    var about: String?
    var asOf: Date?     // the oldest part's time, when a host isn't answering now
    var silent: [String] = []  // the hosts that aren't answering now, by name
    var checked: Date?  // when every host last answered
    var oldest: Pick?
    var feedback: Feedback?

    /// `was`: what each host last said. `now`: the hosts asked just now, nil for one that didn't answer.
    static func look(_ now: [(host: Host, questions: [Question]?)], was: [String: Known], at: Date = .now) -> (glance: Glance, known: [String: Known]) {
        var known: [String: Known] = [:], reached: Set<String> = [], glance = Glance(paired: !now.isEmpty)
        for (host, open) in now {
            if let open {
                let first = open.min { ($0.asked, $0.id) < ($1.asked, $1.id) }
                // not .infinity: JSON has none, and the widget keeps this in a file
                known[host.device] = Known(count: open.count, about: first?.about, asked: first?.asked ?? 0, at: at, hostName: host.name, oldest: first)
                reached.insert(host.device)
            } else {
                glance.silent.append(host.name)
                known[host.device] = was[host.device]
                let from = was[host.device]?.at ?? at
                glance.asOf = min(glance.asOf ?? from, from)
            }
        }
        if glance.paired, glance.silent.isEmpty { glance.checked = at }
        glance.add(known, reached: reached)
        return (glance, known)
    }

    /// The pairings can't be read, as before the first unlock: that isn't having none. What was known, as of then.
    static func unread(was: [String: Known]) -> Glance {
        var glance = Glance(asOf: was.values.map(\.at).min())
        glance.add(was, reached: [])
        return glance
    }

    /// Asks the hosts, and keeps what they say for next time. `hosts` is nil when the pairings can't be read.
    static func ask(_ hosts: [Host]?, file: URL = defaultKnownFile) async -> Glance {
        let was = loadKnown(from: file)
        guard let hosts else { return unread(was: was) }
        let (glance, known) = look(await API.questions(hosts), was: was)
        saveKnown(known, to: file)
        return glance
    }

    /// Builds timeline entries from the latest refresh and any active button-answer feedback.
    static func timeline(
        hosts: [Host]?,
        knownFile: URL = defaultKnownFile,
        replyFile: URL = defaultReplyFile,
        now: Date = .now,
        fetch: @Sendable ([Host]) async -> [(host: Host, questions: [Question]?)] = { await API.questions($0) }
    ) async -> [(date: Date, glance: Glance)] {
        let reply = loadReply(from: replyFile)
        var base: Glance
        if let reply, reply.feedback.active(at: now), now.timeIntervalSince(reply.at) < 2, let kept = reply.glance {
            base = kept
        } else {
            let was = loadKnown(from: knownFile)
            if let hosts {
                let (glance, known) = look(await fetch(hosts), was: was, at: now)
                saveKnown(known, to: knownFile)
                base = glance
            } else {
                base = unread(was: was)
            }
        }
        base.feedback = nil
        if let reply, reply.feedback.active(at: now) {
            var shown = base
            shown.feedback = reply.feedback
            return [(now, shown), (reply.feedback.until, base)]
        }
        if reply != nil { try? FileManager.default.removeItem(at: replyFile) }
        return [(now, base)]
    }

    /// Sends an answer from the medium widget's button, never resending on `.changed` or `.closed`.
    @discardableResult
    static func answer(
        device: String,
        questionID: String,
        seen: String,
        choice: String,
        knownFile: URL = defaultKnownFile,
        replyFile: URL = defaultReplyFile,
        now: Date = .now,
        passcodeRefusal: @Sendable () -> String? = { Passcode.refusal },
        loadHosts: @Sendable () -> Result<[Host], Vault.LoadError> = { Vault().load() },
        send: @Sendable (Host, String, String, String) async throws(Trouble) -> Outcome = { h, id, s, a throws(Trouble) in try await API.answer(h, id: id, seen: s, a) },
        fetch: @Sendable ([Host]) async -> [(host: Host, questions: [Question]?)] = { await API.questions($0) }
    ) async -> Feedback {
        let was = loadKnown(from: knownFile)
        func finish(_ tone: Feedback.Tone, _ words: String, duration: TimeInterval, glance: Glance?) -> Feedback {
            let fb = Feedback(tone: tone, words: words, at: now, until: now.addingTimeInterval(duration))
            saveReply(Reply(feedback: fb, glance: glance, at: now), to: replyFile)
            return fb
        }
        if let why = passcodeRefusal() {
            return finish(.note, why, duration: 10, glance: nil)
        }
        guard case .success(let hosts) = loadHosts() else {
            return finish(.note, "Unlock your iPhone to answer.", duration: 10, glance: unread(was: was))
        }
        guard let host = hosts.first(where: { $0.device == device }) else {
            let (glance, known) = look(await fetch(hosts), was: was, at: now)
            saveKnown(known, to: knownFile)
            return finish(.note, "That host is no longer paired.", duration: 10, glance: glance)
        }
        let outcome: Outcome
        do throws(Trouble) {
            outcome = try await send(host, questionID, seen, choice)
        } catch {
            let words: String
            switch error {
            case .unreachable, .notRunning: words = "Can't reach \(host.name). Your answer wasn't sent."
            case .unpaired: words = "\(host.name) no longer knows this iPhone."
            case .refused(let why): words = why
            }
            var lists = await fetch(hosts)
            if error == .unreachable || error == .notRunning {
                lists = lists.map { $0.host.device == device ? ($0.host, nil) : $0 }
            }
            let (glance, known) = look(lists, was: was, at: now)
            saveKnown(known, to: knownFile)
            return finish(.note, words, duration: 10, glance: glance)
        }
        var adjustedWas = was
        if outcome == .recorded || outcome == .passed || outcome == .closed,
           var old = adjustedWas[device], old.oldest?.id == questionID {
            old.count = max(0, old.count - 1)
            old.oldest = nil
            old.about = nil
            adjustedWas[device] = old
        }
        let (glance, known) = look(await fetch(hosts), was: adjustedWas, at: now)
        saveKnown(known, to: knownFile)
        switch outcome {
        case .recorded:
            return finish(.sent, "Sent “\(choice)”", duration: 3, glance: glance)
        case .passed:
            return finish(.sent, "Sent to Chief: “\(choice)”", duration: 3, glance: glance)
        case .changed:
            return finish(.note, "The question changed, so your answer wasn't sent.", duration: 10, glance: glance)
        case .closed:
            return finish(.note, "Already settled, so your answer wasn't sent.", duration: 10, glance: glance)
        case .held(let why):
            return finish(.note, why, duration: 10, glance: glance)
        }
    }

    private static func loadKnown(from file: URL) -> [String: Known] {
        (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
    }

    private static func saveKnown(_ known: [String: Known], to file: URL) {
        try? JSONEncoder().encode(known).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }

    private static func loadReply(from file: URL) -> Reply? {
        (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode(Reply.self, from: $0) }
    }

    private static func saveReply(_ reply: Reply, to file: URL) {
        try? JSONEncoder().encode(reply).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }

    private mutating func add(_ known: [String: Known], reached: Set<String>) {
        if !known.isEmpty { count = known.values.reduce(0) { $0 + $1.count } }
        let waiting = known.filter { $0.value.count > 0 }.min { ($0.value.asked, $0.key) < ($1.value.asked, $1.key) }
        about = waiting?.value.about
        if let waiting, let q = waiting.value.oldest {
            oldest = Pick(device: waiting.key, hostName: waiting.value.hostName ?? waiting.key, question: q, reachable: reached.contains(waiting.key))
        }
    }

    /// Opens the shown question when one is waiting, or Loft otherwise.
    var link: URL {
        if let oldest { return AppLink.question(device: oldest.device, id: oldest.question.id).url }
        return AppLink.loft.url
    }

    var asOfText: String? {
        asOf.map { "As of \(Self.time($0))" }
    }

    /// Nothing is open as far as it knows, but a host that isn't answering could need you. iOS shows this; it never sends a notification.
    var unsure: Bool { count == 0 && asOf != nil }

    var words: String {
        guard paired else { return "Pair a host" }
        guard let count else { return "Can't reach your host" }
        if unsure { return "Can't promise quiet" }
        return count == 0 ? "Nothing needs you" : count == 1 ? "1 answer needed" : "\(count) answers needed"
    }
    var detail: String? {
        if !paired { return "Open Greenlight to start" }
        if count == nil { return "Check that Tailscale is on" }
        if unsure, let first = silent.first { return silent.count == 1 ? "No answer from \(first)" : "No answer from \(silent.count) hosts" }
        if let asOfText {  // the time first, so a long goal can't cut it off, and apart: it's the oldest host's, not when this question came
            return about.flatMap { silent.isEmpty ? nil : "\(asOfText). \($0) is waiting" } ?? asOfText
        }
        return about.map { "\($0) is waiting" } ?? checked.map { "Checked at \(Self.time($0))" }
    }
    private static func time(_ d: Date) -> String {
        d.formatted(date: Calendar.current.isDateInToday(d) ? .omitted : .abbreviated, time: .shortened)
    }
    /// "check": it's quiet. "needs-fill": it isn't. "alert": it can't say.
    var icon: String { count == nil || unsure ? "alert" : count == 0 ? "check" : "needs-fill" }
}

/// Sends one of the medium widget's answer buttons. Requires the iPhone to be unlocked, matching notification actions.
struct AnswerQuestionIntent: AppIntent {
    static let title: LocalizedStringResource = "Answer Question"
    static let description = IntentDescription("Sends an answer to the longest-waiting Greenlight question.")
    static let authenticationPolicy: IntentAuthenticationPolicy = .requiresLocalDeviceAuthentication

    @Parameter(title: "Host") var device: String
    @Parameter(title: "Question") var questionID: String
    @Parameter(title: "Seen") var seen: String
    @Parameter(title: "Answer") var choice: String

    init() {}

    init(device: String, questionID: String, seen: String, choice: String) {
        self.device = device
        self.questionID = questionID
        self.seen = seen
        self.choice = choice
    }

    func perform() async throws -> some IntentResult {
        await Glance.answer(device: device, questionID: questionID, seen: seen, choice: choice)
        return .result()
    }
}

/// The widget at each size it comes in.
struct Face: View {
    let glance: Glance, family: WidgetFamily

    var body: some View {
        switch family {
        case .accessoryInline: Text(glance.words)
        case .accessoryCircular:
            ZStack {
                AccessoryWidgetBackground()
                if let n = glance.count, n > 0 { Text("\(n)").type(DS.TypeRole.titleLg) } else { Icon(glance.icon, 20) }
            }
            .accessibilityElement()
            .accessibilityLabel(glance.words)
        case .accessoryRectangular: lines(DS.Space.s2).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        case .systemMedium: medium.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        default: lines(DS.Space.s8).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
    }

    private func lines(_ gap: CGFloat) -> some View {
        VStack(alignment: .leading, spacing: gap) {
            if family == .systemSmall {
                Icon(glance.icon).foregroundStyle(glance.icon == "check" ? Color.goInk : glance.icon == "alert" ? .muted : .needs)
            }
            Text(glance.words).type(DS.TypeRole.titleSm).foregroundStyle(family == .systemSmall ? Color.ink : .primary)
            if let detail = glance.detail {
                Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(family == .systemSmall ? Color.muted : .secondary).lineLimit(3).privacySensitive()
            }
        }
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder private var medium: some View {
        if let fb = glance.feedback, fb.tone == .sent {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Icon("check", 20).foregroundStyle(Color.goInk)
                Text(fb.words).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink).lineLimit(2).privacySensitive()
                if let n = glance.count, n > 0 {
                    Text(n == 1 ? "1 more waiting" : "\(n) more waiting").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).monospacedDigit()
                } else if glance.unsure {
                    Text(glance.words).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                } else {
                    Text("Nothing else needs you").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                }
            }
            .accessibilityElement(children: .combine)
        } else if let pick = glance.oldest {
            mediumQuestion(pick)
        } else {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Icon(glance.icon).foregroundStyle(glance.icon == "check" ? Color.goInk : glance.icon == "alert" ? .muted : .needs)
                if let fb = glance.feedback, fb.tone == .note {
                    noteBanner(fb.words)
                }
                Text(glance.words).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                if let detail = glance.detail {
                    Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).lineLimit(2).privacySensitive()
                }
            }
            .accessibilityElement(children: .combine)
        }
    }

    private func mediumQuestion(_ pick: Glance.Pick) -> some View {
        let q = pick.question
        let open = q.options.filter { $0.held == nil }
        let shown = Array(open.prefix(2))
        let extra = open.count - shown.count
        let pickLabel = q.offered?.choice
        let hasPick = shown.contains { $0.label == pickLabel }
        let hasNote = glance.feedback?.tone == .note

        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                Icon(pick.reachable ? "needs-fill" : "alert", 12).foregroundStyle(pick.reachable ? Color.needs : .muted)
                Text(q.headline)
                    .type(DS.TypeRole.label, 500)
                    .foregroundStyle(pick.reachable ? Color.needs : .muted)
                    .lineLimit(1)
                    .privacySensitive()
                Spacer(minLength: DS.Space.s4)
                if let n = glance.count, n > 1 {
                    Text("1 of \(n)")
                        .type(DS.TypeRole.labelSm)
                        .monospacedDigit()
                        .foregroundStyle(Color.muted)
                        .fixedSize()
                }
            }
            if let fb = glance.feedback, fb.tone == .note {
                noteBanner(fb.words)
            }
            Text(q.question)
                .type(DS.TypeRole.titleSm)
                .foregroundStyle(Color.ink)
                .lineLimit(hasNote ? 1 : 2)
                .privacySensitive()
            Spacer(minLength: DS.Space.s4)
            if !pick.reachable {
                HStack(spacing: DS.Space.s4) {
                    Text(glance.asOfText ?? "Can't reach \(pick.hostName)")
                        .type(DS.TypeRole.caption)
                        .foregroundStyle(Color.muted)
                        .lineLimit(1)
                }
            } else if open.isEmpty {
                let reason = q.options.first?.held
                    ?? q.typed_held.flatMap { $0.isEmpty ? nil : $0 }
                    ?? "Open Greenlight to answer"
                Text(reason)
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(Color.muted)
                    .lineLimit(2)
                    .privacySensitive()
            } else {
                HStack(spacing: DS.Space.s8) {
                    ForEach(shown, id: \.self) { option in
                        answerButton(pick: pick, option: option, isChiefPick: option.label == pickLabel, uniformPickHeight: hasPick)
                    }
                    if extra > 0 {
                        Link(destination: glance.link) {
                            Text("+\(extra) more")
                                .type(DS.TypeRole.caption, 500)
                                .foregroundStyle(Color.muted)
                                .fixedSize()
                        }
                        .accessibilityLabel("\(extra) more \(extra == 1 ? "answer" : "answers") in Greenlight")
                    }
                }
            }
        }
    }

    private func answerButton(pick: Glance.Pick, option: Question.Option, isChiefPick: Bool, uniformPickHeight: Bool) -> some View {
        Button(intent: AnswerQuestionIntent(device: pick.device, questionID: pick.question.id, seen: pick.question.seen, choice: option.label)) {
            VStack(spacing: DS.Space.s2) {
                Text(option.label)
                    .type(DS.TypeRole.label, 600)
                    .foregroundStyle(Color.ink)
                    .lineLimit(1)
                    .privacySensitive()
                if isChiefPick {
                    Text("Chief's pick")
                        .type(DS.TypeRole.caption)
                        .foregroundStyle(Color.muted)
                        .lineLimit(1)
                        .privacySensitive()
                }
            }
            .frame(maxWidth: .infinity, minHeight: uniformPickHeight ? 36 : 32)
            .padding(.horizontal, DS.Space.s8)
            .padding(.vertical, DS.Space.s4)
            .background(Color.raised, in: .rect(cornerRadius: DS.Radius.sm))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(Color.edge))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(isChiefPick ? "\(option.label), Chief's pick" : option.label)
    }

    private func noteBanner(_ words: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s4) {
            Icon("alert", 12)
            Text(words).type(DS.TypeRole.caption).lineLimit(2)
        }
        .foregroundStyle(Color.ink)
    }
}
