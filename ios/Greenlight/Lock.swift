import LocalAuthentication
import SwiftUI

/// When Greenlight is open and when it asks who's there: at launch, and after a minute away. The clock counts while the phone sleeps.
struct Gate {
    enum Step { case wait, open, ask }
    static let defaultAway: Duration = .seconds(60)
    let away: Duration
    private(set) var shut = true
    private var left: ContinuousClock.Instant?  // when it was last open, if that may still count
    private var due = false

    init(away: Duration = Self.defaultAway) { self.away = away }

    mutating func leave(_ now: ContinuousClock.Instant) {
        if !shut { left = now }
        (shut, due) = (true, false)
    }

    mutating func enter() { (shut, due) = (true, true) }

    /// The app is in front. It asks once for each time it was opened: a prompt you cancel makes the app active again, and mustn't come back by itself.
    mutating func activate(_ now: ContinuousClock.Instant) -> Step {
        guard shut, due else { return .wait }
        due = false
        defer { left = nil }
        guard let left, now - left < away else { return .ask }
        shut = false
        return .open
    }

    mutating func pass() { shut = false }
}

/// Covers the whole app, sheets and all, until Face ID, Touch ID or the passcode says it's you. In a window of its own, so what you were
/// typing stays, and iOS's picture of the app for the app switcher shows the cover.
@MainActor @Observable final class Lock {
    enum Said: Sendable { case yes, no(String?) }
    #if DEBUG
    private actor Scripted {  // "yes,no,none": one answer per ask; the last one repeats
        private var steps: [String]
        init(_ raw: String) { steps = raw.split(separator: ",").map(String.init) }
        func next() -> Said {
            let said = steps.count > 1 ? steps.removeFirst() : (steps.first ?? "no")
            return said == "yes" ? .yes : .no(said == "none" ? Lock.noPasscode : nil)
        }
    }
    #endif
    static let shared = Lock(away: GreenlightApp.argument("away").flatMap(Double.init).flatMap { $0.isFinite && $0 >= 0 && $0 <= 86_400 ? .seconds($0) : nil } ?? Gate.defaultAway)
    private(set) var asking = false
    private(set) var locked = false  // it asked and didn't get a yes; before that the cover has no words
    private(set) var problem: String?
    var isShut: Bool { gate.shut }
    private var gate: Gate  // observed: what waits for `isShut` to end has to hear of it
    @ObservationIgnored private var window: UIWindow?
    @ObservationIgnored private var task: Task<Void, Never>?
    @ObservationIgnored private var watching: [any NSObjectProtocol] = []
    @ObservationIgnored private let check: @Sendable () async -> Said

    init(away: Duration = Gate.defaultAway, check: (@Sendable () async -> Said)? = nil) {
        self.gate = Gate(away: away)
        self.check = check ?? Lock.makeDefaultCheck()
    }

    func start() {
        guard watching.isEmpty else { return }
        on(UIScene.willConnectNotification) { $0.cover($1) }
        on(UIScene.willEnterForegroundNotification) { $0.gate.enter(); $0.cover($1) }
        on(UIScene.didEnterBackgroundNotification) { $0.leave(.now); $0.cover($1) }
        on(UIScene.didActivateNotification) { me, _ in
            switch me.gate.activate(.now) {
            case .wait: break
            case .open: me.uncover()
            case .ask: me.scheduleAsk()
            }
        }
    }

    func leave(_ now: ContinuousClock.Instant = .now) {
        gate.leave(now)
        (asking, locked, problem) = (false, false, nil)
        task?.cancel()
    }

    func scheduleAsk() {
        guard gate.shut, !asking else { return }
        task?.cancel()
        task = Task { await self.ask() }
    }

    func waitForAsk() async { await task?.value }

    private func on(_ name: Notification.Name, _ act: @escaping @MainActor (Lock, UIWindowScene) -> Void) {
        watching.append(NotificationCenter.default.addObserver(forName: name, object: nil, queue: nil) { [weak self] note in
            let scene = note.object as? UIWindowScene
            MainActor.assumeIsolated { if let self, let scene { act(self, scene) } }
        })
    }

    private func ask() async {
        guard !Task.isCancelled, gate.shut, !asking else { return }
        (asking, problem) = (true, nil)
        let why = await check()
        guard !Task.isCancelled else { return }  // the app was left meanwhile: that yes was for then
        asking = false
        task = nil
        switch why {
        case .yes: (locked, problem) = (false, nil); gate.pass(); uncover()
        case .no(let words): (locked, problem) = (true, words)
        }
    }

    private static func makeDefaultCheck() -> @Sendable () async -> Said {
        #if DEBUG
        if let raw = GreenlightApp.argument("lock") {  // a simulator has no face to show
            let scripted = Scripted(raw)
            return { await scripted.next() }
        }
        #endif
        return { await authenticate() }
    }

    nonisolated private static func authenticate() async -> Said {
        let context = LAContext()
        var missing: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &missing) else {
            return .no(missing?.code == LAError.passcodeNotSet.rawValue ? noPasscode : missing?.localizedDescription)
        }
        do {
            return try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: "Open Greenlight") ? .yes : .no(nil)
        } catch let e as LAError where [.userCancel, .systemCancel, .appCancel].contains(e.code) {
            return .no(nil)
        } catch {
            return .no(error.localizedDescription)
        }
    }

    nonisolated private static let noPasscode = "This iPhone has no passcode. Set one in Settings › Face ID & Passcode, then come back."

    /// Why an answer given on a notification can't count. iOS asks for the passcode before it hands one over, but asks nothing on a phone that
    /// has none, and there the app itself stays shut.
    static var refusal: String? {
        #if DEBUG
        if let raw = GreenlightApp.argument("lock") { return raw.hasSuffix("none") ? noPasscode : nil }
        #endif
        var missing: NSError?
        return LAContext().canEvaluatePolicy(.deviceOwnerAuthentication, error: &missing) ? nil : refusal(for: missing)
    }

    /// Any other trouble says nothing about the passcode, and then iOS has asked for it.
    nonisolated static func refusal(for trouble: NSError?) -> String? { trouble?.code == LAError.passcodeNotSet.rawValue ? noPasscode : nil }

    private func cover(_ scene: UIWindowScene) {
        if let old = window {
            guard old.windowScene !== scene else { return }
            old.isHidden = true  // iOS dropped the scene it covered, and this is a new one
        }
        (locked, problem) = (false, nil)
        for w in scene.windows {  // its words and its keyboard belong to nobody yet
            w.endEditing(true)
            w.accessibilityElementsHidden = true
        }
        let w = UIWindow(windowScene: scene)
        w.windowLevel = .alert + 1
        w.rootViewController = UIHostingController(rootView: Locked(lock: self).preferredColorScheme(GreenlightApp.look))
        w.accessibilityViewIsModal = true
        w.makeKeyAndVisible()
        window = w
    }

    private func uncover() {
        guard let w = window else { return }
        window = nil
        w.isHidden = true
        for other in w.windowScene?.windows ?? [] where other !== w { other.accessibilityElementsHidden = false }
        w.windowScene?.windows.first { $0 !== w && !$0.isHidden }?.makeKey()
        UIAccessibility.post(notification: .screenChanged, argument: nil)
    }
}

/// The cover: plain while the phone looks for you, and a way to try again once it hasn't found you.
struct Locked: View {
    let lock: Lock

    var body: some View {
        ScrollView {
            VStack(spacing: DS.Space.s16) {
                Icon("lock", 32).foregroundStyle(Color.muted)
                if lock.locked {
                    Text("Greenlight is locked").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink)
                        .multilineTextAlignment(.center).accessibilityAddTraits(.isHeader).accessibilityIdentifier("locked")
                    if let problem = lock.problem { Note(words: problem) }
                    Button("Unlock") { lock.scheduleAsk() }.buttonStyle(.ds(.primary)).disabled(lock.asking).accessibilityIdentifier("unlock")
                }
            }
            .padding(DS.Space.s16)
            .containerRelativeFrame(.vertical)
        }
        .scrollBounceBehavior(.basedOnSize)
        .background(Color.canvas)
    }
}
