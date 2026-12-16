import Testing
@testable import FreefallCore

struct FrameSendWindowTests {
    @Test func sendsUpToTheLimitThenKeepsOnlyTheNewest() {
        var w = FrameSendWindow<Int>(limit: 2)
        #expect(w.offer(1) == 1 && w.offer(2) == 2)
        #expect(w.offer(3) == nil && w.offer(4) == nil && w.offer(5) == nil)
        #expect(w.pending == 5 && w.dropped == 2)
        #expect(w.completed() == 5 && w.inFlight == 2 && w.pending == nil)
        #expect(w.completed() == nil && w.completed() == nil && w.inFlight == 0)
        #expect(w.offer(6) == 6)
    }

    @Test func resetForgetsEverything() {
        var w = FrameSendWindow<Int>(limit: 1)
        _ = w.offer(1)
        _ = w.offer(2)
        w.reset()
        #expect(w.inFlight == 0 && w.pending == nil && w.offer(3) == 3)
    }
}
