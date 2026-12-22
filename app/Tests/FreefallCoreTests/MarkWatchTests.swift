import Foundation
import Testing
@testable import FreefallCore

@Suite struct MarkWatchTests {
    typealias W = MarkWatch.Window
    let mail = W(id: 1, x: 0, y: 0, w: 800, h: 600)
    let web = W(id: 2, x: 900, y: 0, w: 800, h: 600)
    let mark = UUID()

    /// One mark at (100, 100) on `mail`, drawn at 10 s, with `list` on screen.
    func watch(_ list: [W]? = nil) -> MarkWatch {
        var m = MarkWatch()
        m.drawn(mark, x: 100, y: 100, windows: list ?? [mail, web], now: 10)
        return m
    }

    @Test func scrollingTheWindowUnderAMarkFadesItOnce() {
        var m = watch()
        #expect(m.scrolled(x: 1000, y: 100, dx: 0, dy: 300, ours: false, now: 11).isEmpty)  // the other window
        #expect(m.scrolled(x: 700, y: 500, dx: 0, dy: -40, ours: false, now: 12) == [mark])  // anywhere in its window
        #expect(m.isEmpty && m.scrolled(x: 700, y: 500, dx: 0, dy: -40, ours: false, now: 12.1).isEmpty)
    }

    @Test func jitterIsNotAScrollButSlowScrollingIs() {
        var m = watch()
        for i in 0..<20 {  // a resting finger: back and forth
            #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: i % 2 == 0 ? 3 : -3, ours: false, now: 11 + Double(i) * 0.02).isEmpty)
        }
        for i in 0..<5 {  // single small ones, seconds apart
            #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 5, ours: false, now: 20 + Double(i)).isEmpty)
        }
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 5, ours: false, now: 30).isEmpty)
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 5, ours: false, now: 30.1).isEmpty)
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 5, ours: false, now: 30.2) == [mark])
    }

    @Test func freefallsOwnScrollCountsOnlyAfterTheFirstSecond() {
        var m = watch()
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 360, ours: true, now: 10.6).isEmpty)
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 360, ours: true, now: 13) == [mark])
        // The user's own scroll counts at once.
        m = watch()
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 360, ours: false, now: 10.2) == [mark])
    }

    @Test func scrollingInFreefallsOwnWindowChangesNothing() {
        let bar = W(id: 9, x: 50, y: 0, w: 300, h: 150, own: true)
        var m = watch([bar, mail, web])
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 300, ours: false, now: 12).isEmpty)
        #expect(m.scrolled(x: 100, y: 300, dx: 0, dy: 300, ours: false, now: 13) == [mark])  // below the bar: Mail
    }

    @Test func movingResizingOrClosingItsWindowFadesIt() {
        func after(_ list: [W]) -> Set<UUID> {
            var m = watch()
            return m.windowsNow(list, ours: false, now: 12)
        }
        #expect(after([mail, web]).isEmpty)
        #expect(after([W(id: 1, x: 1, y: 0, w: 800, h: 600), web]).isEmpty)  // rounding
        #expect(after([W(id: 1, x: 40, y: 0, w: 800, h: 600), web]) == [mark])
        #expect(after([W(id: 1, x: 0, y: 0, w: 700, h: 600), web]) == [mark])
        #expect(after([web]) == [mark])
        // Another window moving behind it does not matter.
        #expect(after([mail, W(id: 2, x: 950, y: 50, w: 800, h: 600)]).isEmpty)
    }

    @Test func anotherWindowInFrontFadesItButItsOwnDoesNot() {
        var m = watch()
        #expect(m.windowsNow([web, mail], ours: false, now: 12) == [mark])
        // Drawn on a window behind: going to that window is following the mark.
        m = watch([web, mail])
        #expect(m.windowsNow([mail, web], ours: false, now: 12).isEmpty)
        #expect(m.windowsNow([web, mail], ours: false, now: 13) == [mark])
        // Freefall's own windows and a browser's status bubble are not "another window".
        m = watch()
        let bar = W(id: 9, x: 50, y: 0, w: 300, h: 150, own: true), bubble = W(id: 8, x: 0, y: 570, w: 400, h: 24)
        #expect(m.windowsNow([bar, bubble, mail, web], ours: false, now: 12).isEmpty)
    }

    @Test func aWindowFreefallJustMovedIsWhereTheMarkSits() {
        var m = watch()
        let moved = W(id: 1, x: 0, y: 40, w: 800, h: 600)
        #expect(m.windowsNow([moved, web], ours: true, now: 10.5).isEmpty)
        #expect(m.windowsNow([moved, web], ours: false, now: 12).isEmpty)
        #expect(m.windowsNow([web, moved], ours: true, now: 13) == [mark])  // later, its own commands count too
    }

    @Test func aMarkOnNoWindowGoesWhenAnotherAppComesForward() {
        var m = MarkWatch()
        m.drawn(mark, x: 850, y: 10, windows: [mail, web], now: 10)  // the menu bar
        #expect(m.scrolled(x: 100, y: 100, dx: 0, dy: 300, ours: false, now: 12).isEmpty)
        #expect(m.windowsNow([mail, web], ours: false, now: 12).isEmpty)
        #expect(m.windowsNow([web, mail], ours: false, now: 13) == [mark])
        m.drawn(mark, x: 850, y: 10, windows: [mail], now: 20)
        m.keep([])
        #expect(m.isEmpty)
    }
}
