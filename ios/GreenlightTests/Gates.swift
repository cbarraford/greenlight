import Foundation
import LocalAuthentication
import Observation
import Testing
@testable import Greenlight

/// When the lock asks who's there.
@Suite struct Gates {
    private let t = ContinuousClock.now

    private func opened() -> Gate {
        var g = Gate()
        g.enter()
        _ = g.activate(t)
        g.pass()
        return g
    }

    @Test func aLaunchAsksOnce() {
        var g = Gate()
        #expect(g.shut && g.activate(t) == .wait)
        g.enter()
        #expect(g.activate(t) == .ask)
        #expect(g.shut && g.activate(t) == .wait, "a cancelled prompt doesn't come back by itself")
        g.pass()
        #expect(!g.shut)
    }

    @Test func aMinuteAwayLocksIt() {
        var g = opened()
        g.leave(t)
        #expect(g.shut, "covered while it's away")
        g.enter()
        #expect(g.activate(t + .seconds(59)) == .open && !g.shut)
        g.leave(t)
        g.enter()
        #expect(g.activate(t + .seconds(60)) == .ask && g.shut)
    }

    @Test func leavingALockedAppNeverOpensIt() {
        var g = opened()
        g.leave(t)
        g.enter()
        #expect(g.activate(t + .seconds(90)) == .ask)
        g.leave(t + .seconds(91))  // cancelled, and straight back
        g.enter()
        #expect(g.activate(t + .seconds(92)) == .ask)
        g = opened()
        g.leave(t)
        g.enter()  // seen for a moment, never in front
        g.leave(t + .seconds(50))
        g.enter()
        #expect(g.activate(t + .seconds(70)) == .ask, "the minute runs from when it was last open")
    }

    @Test @MainActor func backgroundingBeforeQueuedAskNeverChecksOrUncovers() async {
        actor Counter {
            private(set) var n = 0
            func hit() { n += 1 }
        }
        let checks = Counter()
        let lock = Lock {
            await checks.hit()
            return .yes
        }
        lock.scheduleAsk()
        lock.leave(t)  // scene backgrounds synchronously before the queued Task starts
        await lock.waitForAsk()
        #expect(await checks.n == 0 && lock.isShut, "a stale queued ask must not run or uncover after backgrounding")
        lock.scheduleAsk()
        await lock.waitForAsk()
        #expect(await checks.n == 1 && !lock.isShut)
    }

    @Test @MainActor func backgroundingDuringInFlightAskNeverUncovers() async {
        actor GateBox {
            private var waiting: CheckedContinuation<Lock.Said, Never>?
            private var arrived: CheckedContinuation<Void, Never>?
            private var entered = false

            func enter() async -> Lock.Said {
                entered = true
                arrived?.resume()
                arrived = nil
                return await withCheckedContinuation { waiting = $0 }
            }

            func waitUntilEntered() async {
                if entered { return }
                await withCheckedContinuation { arrived = $0 }
            }

            func resume(_ said: Lock.Said) {
                waiting?.resume(returning: said)
                waiting = nil
            }
        }
        let box = GateBox()
        let lock = Lock { await box.enter() }
        lock.scheduleAsk()
        await box.waitUntilEntered()
        #expect(lock.asking && lock.isShut)
        lock.leave(t)  // scene backgrounds while authentication is still in flight
        #expect(!lock.asking && lock.isShut)
        await box.resume(.yes)
        await lock.waitForAsk()
        #expect(lock.isShut && !lock.asking, "a yes that arrives after backgrounding must not uncover")
    }

    @Test @MainActor func leavingAfterFailureClearsLockedState() async {
        let lock = Lock { .no("no passcode") }
        lock.scheduleAsk()
        await lock.waitForAsk()
        #expect(lock.isShut && lock.locked && lock.problem == "no passcode")
        lock.leave(t)  // app switcher and next foreground prompt must not show stale failure words
        #expect(lock.isShut && !lock.locked && lock.problem == nil && !lock.asking)
    }

    @Test func onlyAMissingPasscodeRefusesAnAnswer() {
        func trouble(_ code: LAError.Code) -> NSError { NSError(domain: LAErrorDomain, code: code.rawValue) }
        #expect(Lock.refusal(for: trouble(.passcodeNotSet))?.contains("no passcode") == true)
        #expect(Lock.refusal(for: trouble(.biometryLockout)) == nil && Lock.refusal(for: trouble(.notInteractive)) == nil && Lock.refusal(for: nil) == nil)
    }

    /// Asking about notifications waits for the lock to open, so what watches `isShut` must hear of it.
    @Test @MainActor func openingIsHeard() async {
        let lock = Lock(check: { .yes })
        await confirmation { heard in
            withObservationTracking { _ = lock.isShut } onChange: { heard() }
            lock.scheduleAsk()
            await lock.waitForAsk()
        }
        #expect(!lock.isShut)
    }
}
