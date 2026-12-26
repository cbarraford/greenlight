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
        final class Counter: @unchecked Sendable { var n = 0 }
        let checks = Counter()
        let lock = Lock {
            checks.n += 1
            return .yes
        }
        lock.scheduleAsk()
        lock.leave(t)  // scene backgrounds synchronously before the queued Task starts
        await Task.yield()
        await Task.yield()
        #expect(checks.n == 0 && lock.isShut, "a stale queued ask must not run or uncover after backgrounding")
        lock.scheduleAsk()
        await Task.yield()
        await Task.yield()
        #expect(checks.n == 1 && !lock.isShut)
    }
}
