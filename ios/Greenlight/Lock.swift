import LocalAuthentication
import SwiftUI

/// When Greenlight is open and when it asks who's there: at launch, and after a minute away. The clock counts while the phone sleeps.
struct Gate {
    enum Step { case wait, open, ask }
    static let away: Duration = .seconds(60)
    private(set) var shut = true
    private var left: ContinuousClock.Instant?  // when it was last open, if that may still count
    private var due = false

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
        guard let left, now - left < Self.away else { return .ask }
        shut = false
        return .open
    }

    mutating func pass() { shut = false }
}

/// Covers the whole app, sheets and all, until Face ID, Touch ID or the passcode says it's you. In a window of its own, so what you were
/// typing stays, and iOS's picture of the app for the app switcher shows the cover.
@MainActor @Observable final class Lock {
    enum Said: Sendable { case yes, no(String?) }
    static let shared = Lock()
    private(set) var asking = false
    private(set) var locked = false  // it asked and didn't get a yes; before that the cover has no words
    private(set) var problem: String?
    var isShut: Bool { gate.shut }
    @ObservationIgnored private var gate = Gate()
    @ObservationIgnored private var window: UIWindow?
    @ObservationIgnored private var asked = 0
    @ObservationIgnored private var task: Task<Void, Never>?
    @ObservationIgnored private var watching: [any NSObjectProtocol] = []
    @ObservationIgnored private let check: @Sendable () async -> Said

    init(check: @escaping @Sendable () async -> Said = Lock.check) { self.check = check }

    /// Never in a release build, and never on a phone with its real pairings: a UI test's vault holds none.
    private static var off: Bool {
        if GreenlightApp.argument("lock") != nil { return false }
        #if targetEnvironment(simulator)
        if GreenlightApp.argument("unlocked") != nil { return true }
        #endif
        return GreenlightApp.argument("vault") != nil
    }

    func start() {
        guard !Self.off, watching.isEmpty else { return }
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
        asked += 1
        asking = false
        task?.cancel()
        task = nil
    }

    @discardableResult
    func scheduleAsk() -> Task<Void, Never>? {
        guard gate.shut, !asking else { return nil }
        (asking, problem) = (true, nil)
        asked += 1
        let mine = asked
        task?.cancel()
        let next: Task<Void, Never> = Task { [weak self] in
            await self?.runAsk(mine)
        }
        task = next
        return next
    }

    private func on(_ name: Notification.Name, _ act: @escaping @MainActor (Lock, UIWindowScene) -> Void) {
        watching.append(NotificationCenter.default.addObserver(forName: name, object: nil, queue: nil) { [weak self] note in
            let scene = note.object as? UIWindowScene
            MainActor.assumeIsolated { if let self, let scene { act(self, scene) } }
        })
    }

    private func runAsk(_ mine: Int) async {
        guard mine == asked, !Task.isCancelled, gate.shut else { return }
        let why = await check()
        guard mine == asked, !Task.isCancelled else { return }  // the app was left meanwhile: that yes was for then
        (asking, task) = (false, nil)
        switch why {
        case .yes: gate.pass(); uncover()
        case .no(let words): (locked, problem) = (true, words)
        }
    }

    private static func check() async -> Said {
        if let said = GreenlightApp.argument("lock") { return said == "yes" ? .yes : .no(said == "none" ? noPasscode : nil) }  // UI tests can't show a face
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

    private static let noPasscode = "This iPhone has no passcode. Set one in Settings › Face ID & Passcode, then come back."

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
