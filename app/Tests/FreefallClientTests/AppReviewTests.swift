import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// What a review of the app found: silent Live, cards, displays, replies,
/// pacing. Offline: no capture, no microphone, no windows, no posted events.
@Suite struct AppReviewTests {
    // MARK: Live is silent, its words show

    @Test func liveIsSilentUnlessAskedFor() {
        #expect(SessionConfig().speakLive == false)
    }

    @MainActor @Test func liveWordsShowInFullWhileTheyStillArrive() throws {
        let o = OverlayController()
        let s = ClientSession(config: SessionConfig(), overlay: o)
        for text in ["I found", "I found the invoice"] {
            s.handle(Envelope(type: EventType.liveTranscript, ts: 0, data: ["role": .string("agent"), "text": .string(text)]))
        }
        let b = try #require(o.model.bubble)
        #expect(b.text == "I found the invoice" && b.style == .say)
        #expect(b.visible(at: BuddyModel.now) == b.text.count)
        #expect(!b.expired(at: BuddyModel.now + 2))
    }
}
