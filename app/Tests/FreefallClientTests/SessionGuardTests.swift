import AppKit
import Foundation
import Testing
@testable import FreefallClient

@Suite struct SessionGuardTests {
    @Test func pauseReasonReachesTheHandler() {
        let guardian = SessionGuard()
        var reasons: [String] = []
        guardian.onPause = { reasons.append($0) }
        guardian.simulate("the screen locked")
        #expect(reasons == ["the screen locked"])
    }

    @Test func sleepNotificationPauses() async throws {
        let guardian = SessionGuard()
        var reasons: [String] = []
        guardian.onPause = { reasons.append($0) }
        NSWorkspace.shared.notificationCenter.post(name: NSWorkspace.screensDidSleepNotification, object: nil)
        // Observers run on the main queue: let it turn once.
        try await Task.sleep(nanoseconds: 50_000_000)
        await MainActor.run {}
        #expect(reasons == ["the display went to sleep"])
    }

    @Test func accessibilityCallsTimeOutQuickly() {
        #expect(AXNode.messagingTimeout <= 1)
        _ = AXNode.systemWide  // sets the timeout; must not crash without Accessibility permission
    }
}
