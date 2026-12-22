import Testing
@testable import FreefallCore

@Suite struct DisplayFollowTests {
    @Test func movesOnlyAfterThePointerSettles() {
        var f = DisplayFollow(settle: 1.5)
        #expect(f.next(current: 1, pointer: 1, front: 1, idle: true, now: 0) == nil)
        #expect(f.next(current: 1, pointer: 2, front: 1, idle: true, now: 1) == nil)
        #expect(f.next(current: 1, pointer: 2, front: 1, idle: true, now: 2) == nil)
        #expect(f.next(current: 1, pointer: 2, front: 1, idle: true, now: 2.5) == 2)
        // It has moved: nothing more to do, although the front window is still on 1.
        #expect(f.next(current: 2, pointer: 2, front: 1, idle: true, now: 9) == nil)
    }

    @Test func crossingOverAndBackDoesNotMoveIt() {
        var f = DisplayFollow(settle: 1.5)
        _ = f.next(current: 1, pointer: 1, front: 1, idle: true, now: 0)
        for i in 1...20 {
            #expect(f.next(current: 1, pointer: i % 2 == 0 ? 1 : 2, front: 1, idle: true, now: Double(i)) == nil)
        }
        #expect(f.next(current: 1, pointer: 1, front: 1, idle: true, now: 30) == nil)
    }

    @Test func waitsForTheTaskToEnd() {
        var f = DisplayFollow(settle: 1.5)
        _ = f.next(current: 1, pointer: 1, front: 1, idle: false, now: 0)
        #expect(f.next(current: 1, pointer: 1, front: 2, idle: false, now: 1) == nil)
        #expect(f.next(current: 1, pointer: 1, front: 2, idle: false, now: 60) == nil)
        #expect(f.next(current: 1, pointer: 1, front: 2, idle: true, now: 61) == 2)
    }

    @Test func whereThingsStandAtFirstIsNotAMove() {
        var f = DisplayFollow(settle: 1.5)
        for t in 0...5 { #expect(f.next(current: 1, pointer: nil, front: 2, idle: true, now: Double(t)) == nil) }
        // The pointer was unknown (over Freefall's own bar): the first sight of it is no move either.
        for t in 6...10 { #expect(f.next(current: 1, pointer: 1, front: 2, idle: true, now: Double(t)) == nil) }
    }
}
