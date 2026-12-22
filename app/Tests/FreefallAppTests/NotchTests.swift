import AppKit
import Testing
@testable import FreefallApp

// A 14-inch MacBook Pro: 1512 x 982 pt, a 32 pt menu bar split by the notch.
private let macbook = Notch.measure(
    frame: NSRect(x: 0, y: 0, width: 1512, height: 982), safeTop: 32,
    left: NSRect(x: 0, y: 950, width: 664, height: 32), right: NSRect(x: 848, y: 950, width: 664, height: 32),
    menuBar: 32)

@Test func theNotchIsTheGapBetweenTheTwoMenuBarAreas() {
    #expect(macbook == Notch(width: 184, height: 32, midX: 756, top: 982, real: true))
}

@Test func aScreenWithoutANotchGetsATabAsTallAsItsMenuBar() {
    let frame = NSRect(x: -1920, y: 200, width: 1920, height: 1080)
    let n = Notch.measure(frame: frame, safeTop: 0, left: nil, right: nil, menuBar: 25)
    #expect(n == Notch(width: Notch.tabWidth, height: 25, midX: -960, top: 1280, real: false))
    // A menu bar that hides itself still leaves a tab to click.
    #expect(Notch.measure(frame: frame, safeTop: 0, left: nil, right: nil, menuBar: 0).height == 24)
}

@Test func thePanelHangsFromTheTopEdgeCentredOnTheNotch() {
    let folded = SessionPanel.pinnedOrigin(size: NSSize(width: 260, height: 32), notch: macbook)
    #expect(folded == NSPoint(x: 626, y: 950))
    // The open bar keeps the same top edge and centre, so it opens downward out of the notch.
    let open = SessionPanel.pinnedOrigin(size: NSSize(width: 520, height: 150), notch: macbook)
    #expect(open == NSPoint(x: 496, y: 832))
}
