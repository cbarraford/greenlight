import AppIntents
import LocalAuthentication
import Security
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
        enum Scope: Codable, Hashable, Sendable {
            case any
            case host(String)
            case question(device: String, id: String)
        }
        let tone: Tone
        let words: String
        let until: Date
        var scope: Scope = .any
        func active(at now: Date = .now) -> Bool { now < until }
        func applies(to glance: Glance, hosts: [Host]?) -> Bool {
            switch scope {
            case .any:
                return true
            case .host(let device):
                return hosts?.contains(where: { $0.device == device }) ?? false
            case .question(let device, let id):
                guard hosts?.contains(where: { $0.device == device }) == true else { return false }
                guard let pick = glance.oldest else { return true }
                return pick.device == device && pick.question.id == id
            }
        }
    }

    /// Saved after an interactive answer button runs so the immediate timeline reload shows its outcome and transitions cleanly.
    struct Reply: Codable, Hashable, Sendable {
        let id: UUID
        let feedback: Feedback
        let glance: Glance?
        let hostDevices: Set<String>?
        var reached: Set<String>? = nil
        var known: [String: Known]? = nil
        let at: Date
    }

    static let widgetKind = "answers"

    /// Shared persistence for widget cache and answer feedback across the app and widget extension processes.
    struct Box: Sendable {
        enum KeychainRead: Sendable { case data(Data), notFound, failed }

        let loadKnown: @Sendable () -> [String: Known]?
        let saveKnown: @Sendable ([String: Known]) -> Void
        let loadReply: @Sendable () -> Reply?
        let saveReply: @Sendable (Reply) -> Void
        let clearReply: @Sendable () -> Void

        /// Shared Keychain storage (same access group as `Vault`), with one-time migration from legacy `known.json`.
        static let shared = Box.keychain(service: "greenlight", prefix: "widget-", legacyKnownFile: defaultKnownFile)

        static func keychain(
            service: String = "greenlight",
            prefix: String = "widget-",
            legacyKnownFile: URL? = nil,
            read: @escaping @Sendable (String, String) -> KeychainRead = { readKeychain(service: $0, account: $1) },
            write: @escaping @Sendable (Data, String, String) -> Bool = { writeKeychain($0, service: $1, account: $2) },
            delete: @escaping @Sendable (String, String) -> Void = { deleteKeychain(service: $0, account: $1) }
        ) -> Box {
            let knownAccount = prefix + "known"
            let replyAccount = prefix + "reply"
            return Box(
                loadKnown: {
                    switch read(service, knownAccount) {
                    case .data(let data):
                        return (try? JSONDecoder().decode([String: Known].self, from: data)) ?? [:]
                    case .notFound:
                        guard let legacyKnownFile,
                              let data = try? Data(contentsOf: legacyKnownFile),
                              let decoded = try? JSONDecoder().decode([String: Known].self, from: data) else { return [:] }
                        return decoded
                    case .failed:
                        return nil
                    }
                },
                saveKnown: { known in
                    guard let data = try? JSONEncoder().encode(known) else { return }
                    if write(data, service, knownAccount), let legacyKnownFile {
                        try? FileManager.default.removeItem(at: legacyKnownFile)
                    }
                },
                loadReply: {
                    guard case .data(let data) = read(service, replyAccount) else { return nil }
                    return try? JSONDecoder().decode(Reply.self, from: data)
                },
                saveReply: { reply in
                    guard let data = try? JSONEncoder().encode(reply) else { return }
                    _ = write(data, service, replyAccount)
                },
                clearReply: {
                    delete(service, replyAccount)
                }
            )
        }

        static func files(known: URL, reply: URL) -> Box {
            Box(
                loadKnown: {
                    (try? Data(contentsOf: known)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
                },
                saveKnown: { val in
                    try? JSONEncoder().encode(val).write(to: known, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                },
                loadReply: {
                    (try? Data(contentsOf: reply)).flatMap { try? JSONDecoder().decode(Reply.self, from: $0) }
                },
                saveReply: { val in
                    try? JSONEncoder().encode(val).write(to: reply, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                },
                clearReply: {
                    try? FileManager.default.removeItem(at: reply)
                }
            )
        }

        static func clearKeychain(service: String = "greenlight", prefix: String) {
            deleteKeychain(service: service, account: prefix + "known")
            deleteKeychain(service: service, account: prefix + "reply")
        }

        private static func readKeychain(service: String, account: String) -> KeychainRead {
            let query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: service,
                kSecAttrAccount: account,
                kSecReturnData: true,
            ]
            var out: CFTypeRef?
            let code = SecItemCopyMatching(query as CFDictionary, &out)
            if code == errSecItemNotFound { return .notFound }
            guard code == errSecSuccess, let data = out as? Data else { return .failed }
            return .data(data)
        }

        private static func writeKeychain(_ data: Data, service: String, account: String) -> Bool {
            let query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: service,
                kSecAttrAccount: account,
            ]
            let attrs: [CFString: Any] = [
                kSecValueData: data,
                kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            ]
            let code = SecItemUpdate(query as CFDictionary, attrs as CFDictionary)
            if code == errSecSuccess { return true }
            guard code == errSecItemNotFound else { return false }
            let added = SecItemAdd(query.merging(attrs) { $1 } as CFDictionary, nil)
            if added == errSecSuccess { return true }
            if added == errSecDuplicateItem {
                return SecItemUpdate(query as CFDictionary, attrs as CFDictionary) == errSecSuccess
            }
            return false
        }

        private static func deleteKeychain(service: String, account: String) {
            let query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: service,
                kSecAttrAccount: account,
            ]
            SecItemDelete(query as CFDictionary)
        }
    }

    static let defaultKnownFile = URL.cachesDirectory.appending(path: "known.json")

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

    /// Avoids overwriting persisted cache after a failed Keychain read unless every host answered this refresh.
    private static func saveIfSafe(_ known: [String: Known], loadedWas: [String: Known]?, lists: [(host: Host, questions: [Question]?)], to box: Box) {
        if loadedWas != nil || lists.allSatisfy({ $0.questions != nil }) {
            box.saveKnown(known)
        }
    }

    /// Builds timeline entries from the latest refresh and any active button-answer feedback.
    static func timeline(
        loadHosts: @Sendable () -> [Host]? = { try? Vault().load().get() },
        box: Box = .shared,
        clock: @Sendable () -> Date = { .now },
        fetch: @Sendable ([Host]) async -> [(host: Host, questions: [Question]?)] = { await API.questions($0) }
    ) async -> [(date: Date, glance: Glance)] {
        let initialReply = box.loadReply()
        let startNow = clock()
        var hosts = loadHosts()
        let startDevices = hosts.map { Set($0.map(\.device)) }
        var base: Glance
        var activeReply = initialReply

        if let reply = initialReply,
           let startDevices,
           reply.hostDevices == startDevices,
           reply.feedback.active(at: startNow),
           startNow.timeIntervalSince(reply.at) < 2,
           let kept = reply.glance {
            base = kept
        } else {
            let loadedWas = box.loadKnown()
            if let initialHosts = hosts {
                let fetched = await fetch(initialHosts)
                // Revalidate pairings after network I/O so an unpair mid-fetch never resurrects a removed host.
                hosts = loadHosts()
                if let latestHosts = hosts {
                    let latestDevices = Set(latestHosts.map(\.device))
                    let latestReply = box.loadReply()
                    if latestReply?.id != initialReply?.id, let latest = latestReply, latest.hostDevices != nil, let kept = latest.glance {
                        // An interactive answer completed while our fetch was in flight; never roll back its newer state.
                        activeReply = latest
                        if latest.hostDevices == latestDevices {
                            base = kept
                        } else {
                            let latestLoaded = box.loadKnown()
                            var merged = (latestLoaded ?? loadedWas ?? [:]).filter { latestDevices.contains($0.key) }
                            if let replyKnown = latest.known {
                                for (dev, entry) in replyKnown where latestDevices.contains(dev) {
                                    merged[dev] = entry
                                }
                            }
                            if latestLoaded != nil { box.saveKnown(merged) }
                            let now = clock()
                            let keptReached = Set(latest.reached ?? []).intersection(latestDevices)
                            var g = Glance(paired: !latestHosts.isEmpty)
                            for h in latestHosts where !keptReached.contains(h.device) {
                                let ts = merged[h.device]?.at ?? now
                                g.asOf = min(g.asOf ?? ts, ts)
                            }
                            g.add(merged, reached: keptReached)
                            base = g
                        }
                    } else {
                        if latestReply?.id != initialReply?.id { activeReply = latestReply }
                        let byDevice = Dictionary(fetched.map { ($0.host.device, $0.questions) }) { _, b in b }
                        let validFetched = latestHosts.map { (host: $0, questions: byDevice[$0.device] ?? nil) }
                        let latestLoadedWas = box.loadKnown()
                        let currentWas = (latestLoadedWas ?? loadedWas ?? [:]).filter { latestDevices.contains($0.key) }
                        let (glance, known) = look(validFetched, was: currentWas, at: clock())
                        saveIfSafe(known, loadedWas: latestLoadedWas, lists: validFetched, to: box)
                        base = glance
                    }
                } else {
                    base = unread(was: box.loadKnown() ?? loadedWas ?? [:])
                }
            } else {
                base = unread(was: loadedWas ?? [:])
            }
        }
        let now = clock()
        base.feedback = nil
        if let reply = activeReply, reply.feedback.active(at: now), reply.feedback.applies(to: base, hosts: hosts) {
            var shown = base
            shown.feedback = reply.feedback
            return [(now, shown), (reply.feedback.until, base)]
        }
        if let initial = initialReply, !initial.feedback.active(at: now), box.loadReply()?.id == initial.id {
            box.clearReply()
        }
        return [(now, base)]
    }

    /// Sends an answer from the medium widget's button, never resending on `.changed` or `.closed`.
    @discardableResult
    static func answer(
        device: String,
        questionID: String,
        seen: String,
        choice: String,
        box: Box = .shared,
        clock: @Sendable () -> Date = { .now },
        passcodeRefusal: @Sendable () -> String? = { Passcode.refusal },
        loadHosts: @Sendable () -> Result<[Host], Vault.LoadError> = { Vault().load() },
        send: @Sendable (Host, String, String, String) async throws(Trouble) -> Outcome = { h, id, s, a throws(Trouble) in try await API.answer(h, id: id, seen: s, a) },
        fetch: @Sendable ([Host], String?) async -> [(host: Host, questions: [Question]?)] = { await API.questions($0, first: $1) }
    ) async -> Feedback {
        let loadedWas = box.loadKnown()
        let was = loadedWas ?? [:]
        func finish(
            _ tone: Feedback.Tone,
            _ words: String,
            duration: TimeInterval,
            scope: Feedback.Scope,
            glance: Glance?,
            hosts: [Host]?,
            reached: Set<String>? = nil,
            known: [String: Known]? = nil
        ) -> Feedback {
            let doneAt = clock()
            let fb = Feedback(tone: tone, words: words, until: doneAt.addingTimeInterval(duration), scope: scope)
            let devices = hosts.map { Set($0.map(\.device)) }
            box.saveReply(Reply(id: UUID(), feedback: fb, glance: glance, hostDevices: devices, reached: reached, known: known, at: doneAt))
            return fb
        }
        func reachedSet(_ lists: [(host: Host, questions: [Question]?)]) -> Set<String> {
            Set(lists.compactMap { $0.questions == nil ? nil : $0.host.device })
        }
        if let why = passcodeRefusal() {
            return finish(.note, why, duration: 10, scope: .any, glance: nil, hosts: nil)
        }
        let hosts: [Host]
        switch loadHosts() {
        case .success(let loaded):
            hosts = loaded
        case .failure(.unavailable):
            return finish(.note, "Unlock your iPhone to answer.", duration: 10, scope: .any, glance: unread(was: was), hosts: nil)
        case .failure(.corrupt):
            return finish(.note, Vault.LoadError.corrupt.message, duration: 10, scope: .any, glance: unread(was: was), hosts: nil)
        }
        guard let host = hosts.first(where: { $0.device == device }) else {
            let lists = await fetch(hosts, nil)
            let (glance, known) = look(lists, was: was, at: clock())
            saveIfSafe(known, loadedWas: loadedWas, lists: lists, to: box)
            return finish(.note, "That host is no longer paired.", duration: 10, scope: .any, glance: glance, hosts: hosts, reached: reachedSet(lists), known: known)
        }
        let outcome: Outcome
        do throws(Trouble) {
            outcome = try await send(host, questionID, seen, choice)
        } catch {
            switch error {
            case .unreachable, .notRunning:
                let others = hosts.filter { $0.device != device }
                let rest = others.isEmpty ? [] : await fetch(others, "")
                let lists = rest + [(host, nil)]
                let (glance, known) = look(lists, was: was, at: clock())
                saveIfSafe(known, loadedWas: loadedWas, lists: lists, to: box)
                return finish(.note, "Can't reach \(host.name). Your answer may not have arrived.", duration: 10, scope: .question(device: device, id: questionID), glance: glance, hosts: hosts, reached: reachedSet(lists), known: known)
            case .unpaired:
                var trimmedWas = was
                trimmedWas.removeValue(forKey: device)
                let others = hosts.filter { $0.device != device }
                let lists = others.isEmpty ? [] : await fetch(others, "")
                let (glance, known) = look(lists, was: trimmedWas, at: clock())
                saveIfSafe(known, loadedWas: loadedWas, lists: lists, to: box)
                return finish(.note, "\(host.name) no longer knows this iPhone.", duration: 10, scope: .any, glance: glance, hosts: hosts, reached: reachedSet(lists), known: known)
            case .refused(let why):
                let lists = await fetch(hosts, device)
                let (glance, known) = look(lists, was: was, at: clock())
                saveIfSafe(known, loadedWas: loadedWas, lists: lists, to: box)
                return finish(.note, why, duration: 10, scope: .question(device: device, id: questionID), glance: glance, hosts: hosts, reached: reachedSet(lists), known: known)
            }
        }
        var adjustedWas = was
        if outcome == .recorded || outcome == .passed || outcome == .closed,
           var old = adjustedWas[device], old.oldest?.id == questionID {
            old.count = max(0, old.count - 1)
            old.oldest = nil
            old.about = nil
            adjustedWas[device] = old
        }
        let lists = await fetch(hosts, device)
        let (glance, known) = look(lists, was: adjustedWas, at: clock())
        saveIfSafe(known, loadedWas: loadedWas, lists: lists, to: box)
        let reached = reachedSet(lists)
        switch outcome {
        case .recorded:
            return finish(.sent, "Sent “\(choice)”", duration: 3, scope: .host(device), glance: glance, hosts: hosts, reached: reached, known: known)
        case .passed:
            return finish(.sent, "Sent to Chief: “\(choice)”", duration: 3, scope: .host(device), glance: glance, hosts: hosts, reached: reached, known: known)
        case .changed:
            return finish(.note, "The question changed, so your answer wasn't sent.", duration: 10, scope: .question(device: device, id: questionID), glance: glance, hosts: hosts, reached: reached, known: known)
        case .closed:
            return finish(.note, "That question was already settled, so your answer wasn't sent.", duration: 10, scope: .host(device), glance: glance, hosts: hosts, reached: reached, known: known)
        case .held(let why):
            return finish(.note, why, duration: 10, scope: .question(device: device, id: questionID), glance: glance, hosts: hosts, reached: reached, known: known)
        }
    }

    private mutating func add(_ known: [String: Known], reached: Set<String>) {
        if !known.isEmpty { count = known.values.reduce(0) { $0 + $1.count } }
        let withQuestion = known.filter { $0.value.count > 0 && $0.value.oldest != nil }
        let picked = withQuestion.min { ($0.value.asked, $0.key) < ($1.value.asked, $1.key) }
        if let picked, let q = picked.value.oldest {
            oldest = Pick(device: picked.key, hostName: picked.value.hostName ?? picked.key, question: q, reachable: reached.contains(picked.key))
        }
        let withAbout = known.filter { $0.value.count > 0 && $0.value.about != nil }
        about = picked?.value.about ?? withAbout.min { ($0.value.asked, $0.key) < ($1.value.asked, $1.key) }?.value.about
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
    static let title: LocalizedStringResource = "Answer question"
    static let description = IntentDescription("Sends an answer to the longest-waiting Greenlight question.")
    static let authenticationPolicy: IntentAuthenticationPolicy = .requiresLocalDeviceAuthentication
    static let isDiscoverable: Bool = false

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
        await execute()
        return .result()
    }

    @discardableResult
    func execute(
        box: Glance.Box = .shared,
        clock: @Sendable () -> Date = { .now },
        passcodeRefusal: @Sendable () -> String? = { Passcode.refusal },
        loadHosts: @Sendable () -> Result<[Host], Vault.LoadError> = { Vault().load() },
        send: @Sendable (Host, String, String, String) async throws(Trouble) -> Outcome = { h, id, s, a throws(Trouble) in try await API.answer(h, id: id, seen: s, a) },
        fetch: @Sendable ([Host], String?) async -> [(host: Host, questions: [Question]?)] = { await API.questions($0, first: $1) },
        reload: @Sendable (String) -> Void = { WidgetCenter.shared.reloadTimelines(ofKind: $0) }
    ) async -> Glance.Feedback {
        let fb = await Glance.answer(
            device: device, questionID: questionID, seen: seen, choice: choice,
            box: box, clock: clock, passcodeRefusal: passcodeRefusal,
            loadHosts: loadHosts, send: send, fetch: fetch
        )
        reload(Glance.widgetKind)
        return fb
    }
}

/// The widget at each size it comes in.
struct Face: View {
    let glance: Glance, family: WidgetFamily
    @Environment(\.dynamicTypeSize) private var textSize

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
        case .systemMedium: medium.dynamicTypeSize(...DynamicTypeSize.accessibility1).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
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
                Text(fb.words).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink).lineLimit(textSize.isAccessibilitySize ? 1 : 2).privacySensitive()
                if let n = glance.count, n > 0 {
                    Text(n == 1 ? "1 more waiting" : "\(n) more waiting").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).monospacedDigit()
                } else if glance.unsure {
                    Text(glance.words).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                } else if glance.count == 0 {
                    Text("Nothing else needs you").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                }
            }
            .accessibilityElement(children: .combine)
        } else if let pick = glance.oldest {
            ViewThatFits(in: .vertical) {  // the widget never grows, so larger words leave room for fewer of them; a tap opens the rest
                mediumQuestion(pick)
                mediumQuestion(pick, lines: 1)
                mediumQuestion(pick, header: false, lines: 1)
                if glance.feedback?.tone == .note { mediumQuestion(pick, header: false, lines: 1, footer: false) }  // the answers are back once the note goes
            }
        } else {
            ViewThatFits(in: .vertical) {
                mediumWords()
                mediumWords(icon: false)
                mediumWords(icon: false, lines: 1)  // never without its "As of": old news says so
            }
        }
    }

    /// The medium widget with no question to show.
    private func mediumWords(icon: Bool = true, lines: Int = 2) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if icon { Icon(glance.icon).foregroundStyle(glance.icon == "check" ? Color.goInk : glance.icon == "alert" ? .muted : .needs) }
            if let fb = glance.feedback, fb.tone == .note {
                noteBanner(fb.words)
            }
            Text(glance.words).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            if let detail = glance.detail {
                Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).lineLimit(lines).privacySensitive()
            }
        }
        .accessibilityElement(children: .combine)
    }

    /// Up to two open answers for the medium widget, keeping Chief's pick visible when it sits further down the list.
    static func visibleOptions(for q: Question) -> [Question.Option] {
        let choices = q.options.filter { $0.held == nil }
        guard choices.count > 2,
              let pickLabel = q.offered?.choice,
              let pickIndex = choices.firstIndex(where: { $0.label == pickLabel }),
              pickIndex >= 2 else {
            return Array(choices.prefix(2))
        }
        return [choices[0], choices[pickIndex]]
    }

    private func mediumQuestion(_ pick: Glance.Pick, header: Bool = true, lines: Int = 2, footer: Bool = true) -> some View {
        let q = pick.question
        let open = q.options.filter { $0.held == nil }
        let shown = Self.visibleOptions(for: q)
        let extra = open.count - shown.count
        let pickLabel = q.offered?.choice
        let hasPick = shown.contains { $0.label == pickLabel }
        let hasNote = glance.feedback?.tone == .note

        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            if header {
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
            }
            if let fb = glance.feedback, fb.tone == .note {
                noteBanner(fb.words)
            }
            Text(q.question)
                .type(DS.TypeRole.titleSm)
                .foregroundStyle(Color.ink)
                .lineLimit(hasNote ? 1 : lines)
                .privacySensitive()
                .invalidatableContent()
            Spacer(minLength: DS.Space.s4)
            if !footer {
                EmptyView()
            } else if !pick.reachable {
                HStack(spacing: DS.Space.s4) {
                    Text(glance.asOfText ?? "Can't reach \(pick.hostName)")
                        .type(DS.TypeRole.caption)
                        .foregroundStyle(Color.muted)
                        .lineLimit(1)
                        .privacySensitive()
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
                .fixedSize(horizontal: false, vertical: true)  // both answers as tall as the taller one, at any text size
                .invalidatableContent()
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
            .frame(maxWidth: .infinity, minHeight: uniformPickHeight ? 36 : 32, maxHeight: .infinity)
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
            Text(words).type(DS.TypeRole.caption).lineLimit(2).privacySensitive()
        }
        .foregroundStyle(Color.ink)
    }
}
