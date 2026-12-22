import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// What a review of the app found: silent Live, cards, displays, replies,
/// pacing. Offline: no capture, no microphone, no windows, no posted events.
@Suite struct AppReviewTests {
    // MARK: Approval cards

    @MainActor @Test func aCardStaysUpAsLongAsTheBrainWaits() {
        let o = OverlayController()
        let s = ClientSession(config: SessionConfig(), overlay: o)
        s.confirm(ConfirmRequest(confirmID: "c", cmdID: "1", summary: "Press Send", countdown: 60))
        #expect(o.model.confirm?.total == 60)
        s.confirm(ConfirmRequest(confirmID: "r", cmdID: nil, summary: "open Safari", countdown: 30, readBack: true))
        #expect(o.model.confirm?.total == 30)
    }

    // MARK: Displays

    @MainActor @Test func captureStaysWhileATaskRuns() {
        let s = ClientSession(config: SessionConfig())
        func task(_ id: String, _ state: String) {
            s.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: ["task_id": .string(id), "state": .string(state), "title": "t"]))
        }
        func label(_ l: String) { s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string(l)])) }
        #expect(s.canMoveCapture)
        task("1", "active")
        #expect(!s.canMoveCapture)
        task("0", "done")  // another, older task
        #expect(!s.canMoveCapture)
        task("1", "done")
        #expect(s.canMoveCapture)
        label("Thinking")
        #expect(!s.canMoveCapture)
        label("Listening")
        #expect(s.canMoveCapture)
        s.inFlight = WireCommand(cmdID: "c", line: "press a")
        #expect(!s.canMoveCapture)
    }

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
