import AppKit
import Testing
@testable import FreefallApp

@Test func cloudIsPinnedToTheTopCentreWhateverItsSize() {
    let area = NSRect(x: 0, y: 0, width: 1512, height: 944)  // visibleFrame under the menu bar
    let cloud = SessionPanel.pinnedOrigin(size: NSSize(width: 68, height: 68), area: area)
    #expect(cloud == NSPoint(x: 722, y: 868))
    // The open bar keeps the same top edge and centre, so it opens downward from the cloud.
    let bar = SessionPanel.pinnedOrigin(size: NSSize(width: 548, height: 160), area: area)
    #expect(bar.x + 274 == 756 && bar.y + 160 == 936)
}

@Test func cloudFollowsTheMenuBarScreenOrigin() {
    let area = NSRect(x: -1920, y: 200, width: 1920, height: 1055)
    let p = SessionPanel.pinnedOrigin(size: NSSize(width: 68, height: 68), area: area)
    #expect(p == NSPoint(x: -994, y: 1179))
}
