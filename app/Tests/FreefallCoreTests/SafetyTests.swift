import Testing
@testable import FreefallCore

@Suite struct SafetyTests {
    @Test func escapeTwiceWithinOneSecond() {
        var k = KillSwitch()
        let first = k.onEscape(at: 1.0)
        let second = k.onEscape(at: 1.8)
        #expect(!first)
        #expect(second)
        #expect(k.stopped)
        var k2 = KillSwitch()
        let a = k2.onEscape(at: 1.0)
        let b = k2.onEscape(at: 2.5)
        #expect(!a && !b)
        #expect(!k2.stopped)
    }

    /// Feed a sequence of inputs, return the decisions.
    func run(_ a: inout InputArbiter, _ events: [(ObservedInput, Bool)]) -> [InputArbiter.Decision] {
        events.map { a.observe($0.0, agentBusy: $0.1) }
    }

    @Test func arbiterIgnoresOwnTaggedEvents() {
        var a = InputArbiter()
        let d = run(&a, [(ObservedInput(kind: .mouseDown, userData: Freefall.eventTag, time: 1), true)])
        #expect(d == [.ignore])
        #expect(a.lastUserInput == nil)
    }

    @Test func arbiterInterruptsOnUserInputOnlyWhenBusy() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 1), false),
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 2), true),
            (ObservedInput(kind: .mouseDown, time: 3), true),
            (ObservedInput(kind: .scroll, time: 4), true),
            (ObservedInput(kind: .keyUp, keyCode: 0, time: 5), true),
        ])
        #expect(d == [.ignore, .interrupt, .interrupt, .interrupt, .ignore])
        #expect(a.idleFor(now: 6) == 1)
    }

    @Test func smallMouseJitterDoesNotInterrupt() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .mouseMove, time: 1.0), true),
            (ObservedInput(kind: .mouseMove, time: 1.5), true),
            (ObservedInput(kind: .mouseMove, time: 1.55), true),
            (ObservedInput(kind: .mouseMove, time: 1.6), true),
        ])
        #expect(d == [.ignore, .ignore, .ignore, .interrupt])
    }

    @Test func escapeTwiceKillsEvenWhenIdle() {
        var a = InputArbiter()
        let esc = Keys.escapeKeyCode
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.0), false),
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.4), false),
        ])
        #expect(d == [.ignore, .killAll])
    }

    @Test func staleTargets() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: nil)
        h.record(seq: 2, ts: 1.0, changedRect: [0, 0, 100, 100])
        // young command: never stale
        #expect(!h.isStale(seq: 1, now: 1.0))
        // old, and the screen changed since: stale
        #expect(h.isStale(seq: 1, now: 2.0))
        // old, but the change is far from the target: still fresh
        #expect(!h.isStale(seq: 1, now: 2.0, point: (900, 700)))
        #expect(h.isStale(seq: 1, now: 2.0, point: (120, 120)))
        // newest frame, nothing changed since
        #expect(!h.isStale(seq: 2, now: 9.0))
        // unknown seq or none: keep
        #expect(!h.isStale(seq: 99, now: 9.0))
        #expect(!h.isStale(seq: nil, now: 9.0))
    }

    @Test func onlyAChangeAtTheTargetMakesASlowAnswerStale() {
        func frame(_ paint: (Int, Int) -> UInt8?) -> LumaGrid {  // 1280 x 800, a sample every 5 px
            var cells = [UInt8](repeating: 100, count: 256 * 160)
            for r in 0..<160 { for c in 0..<256 { if let v = paint(c * 5, r * 5) { cells[r * 256 + c] = v } } }
            return LumaGrid(cells: cells, cols: 256, rows: 160, width: 1280, height: 800)
        }
        func history(_ now: LumaGrid) -> FrameHistory {
            var h = FrameHistory(staleMs: 1500)
            h.record(seq: 1, ts: 0, changedRect: nil, grid: frame { _, _ in nil })
            // One box around everything that moved covers the whole screen.
            h.record(seq: 2, ts: 3, changedRect: [0, 0, 1280, 800], grid: now)
            return h
        }
        // A video in one corner and the clock in the other, 3 and 15 s later.
        let elsewhere = history(frame { x, y in (x < 300 && y < 200) || (x > 1200 && y > 750) ? 220 : nil })
        #expect(!elsewhere.isStale(seq: 1, now: 3.1, point: (640, 400)))
        #expect(!elsewhere.isStale(seq: 1, now: 15, point: (640, 400)))
        #expect(elsewhere.isStale(seq: 1, now: 3.1, point: (150, 100)))
        // A blinking caret in the target field is no change; a dialog over it is.
        #expect(!history(frame { x, y in x == 640 && abs(y - 400) < 8 ? 0 : nil }).isStale(seq: 1, now: 3.1, point: (640, 400)))
        let dialog = history(frame { x, y in x > 500 && x < 800 && y > 300 && y < 500 ? 250 : nil })
        let why = dialog.staleness(seq: 1, now: 3.1, point: (640, 400))
        #expect(why?.seq == 1 && why?.latest == 2 && why?.age == 3.1 && why?.changed?.count == 4)
        // It changed and changed back: the target is what the model saw.
        var back = dialog
        back.record(seq: 3, ts: 4, changedRect: [500, 300, 300, 200], grid: frame { _, _ in nil })
        #expect(!back.isStale(seq: 1, now: 4.1, point: (640, 400)))
        // A frame of another size: the point is somewhere else now.
        var resized = frame { _, _ in nil }
        resized.width = 1440
        #expect(history(resized).isStale(seq: 1, now: 3.1, point: (640, 400)))
    }

    @Test func heartbeatsNeverMakeACommandStale() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, 872, 576])
        h.record(seq: 2, ts: 1.0, changedRect: [])  // heartbeat: same picture
        h.record(seq: 3, ts: 2.0, changedRect: [])
        #expect(!h.isStale(seq: 1, now: 3.0, point: (100, 100)))
        h.record(seq: 4, ts: 2.5, changedRect: nil)  // unknown region still counts
        #expect(h.isStale(seq: 1, now: 3.0, point: (100, 100)))
    }
}
