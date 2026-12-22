import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// What a review of the app found: silent Live, cards, displays, replies,
/// pacing. Offline: no capture, no microphone, no windows, no posted events.
@Suite struct AppReviewTests {
    // MARK: Approval cards

    @Test func thePillStaysOnAScreenThatIsThere() {
        let main = CGRect(x: 0, y: 0, width: 1000, height: 800), right = CGRect(x: 1000, y: 0, width: 500, height: 400)
        #expect(BuddyModel.pillScreen(tip: CGPoint(x: 1200, y: 50), screens: [main, right]) == right)
        #expect(BuddyModel.pillScreen(tip: CGPoint(x: 1200, y: 50), screens: [main]) == main)  // unplugged
        #expect(BuddyModel.pillScreen(tip: CGPoint(x: 1000, y: 50), screens: [main, right]) == right)  // one screen, not both
        #expect(BuddyModel.pillScreen(tip: .zero, screens: []) == nil)
    }

    @Test func thePillIsAlwaysAllOnScreen() {
        let screen = CGSize(width: 1000, height: 800), pill = CGSize(width: 400, height: 34)
        func center(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            BuddyModel.pillCenter(body: CGPoint(x: x, y: y), pill: pill, screen: screen)
        }
        #expect(center(500, 300) == CGPoint(x: 500, y: 300 + Theme.Buddy.pillGap + 15))  // room: under the buddy
        for p in [center(5, 795), center(995, 795), center(1200, -50), center(-300, 2000)] {
            #expect(p.x >= 200 && p.x <= 800 && p.y >= 17 && p.y <= 783)
        }
    }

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

    // MARK: Replies and questions

    @Test func aQuestionWaitsForItsAnswer() {
        func bubble(_ t: String) -> BuddyModel.Bubble { .init(text: t, style: .say, start: 0) }
        #expect(bubble("Which one, the first or the second?").isQuestion)
        #expect(bubble("Shall I send \"Hi\"? ").isQuestion && !bubble("Done.").isQuestion)
        #expect(!bubble("Which one?").expired(at: 60) && bubble("Which one?").opacity(at: 60) == 1)
        #expect(bubble("Which one?").expired(at: BuddyModel.Bubble.questionSeconds + 5))  // not for ever
        // A reply stays long enough to read: 40 words take more than the old 5 s.
        let long = bubble(Array(repeating: "word", count: 40).joined(separator: " "))
        #expect(!long.expired(at: 9) && long.expired(at: 20))
    }

    @MainActor @Test func anAnswerOrANewRequestTakesTheQuestionDown() {
        let o = OverlayController()
        let s = ClientSession(config: SessionConfig(), overlay: o)
        func task(_ id: String, _ state: String) {
            s.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: ["task_id": .string(id), "state": .string(state), "title": "t"]))
        }
        task("1", "active")
        s.say("Which one?")
        task("1", "active")  // the task list is sent again: same request
        task("1", "done")
        #expect(o.model.bubble != nil)
        task("2", "active")
        #expect(o.model.bubble == nil)
        s.say("Which one?")
        s.sendText("the first")
        #expect(o.model.bubble == nil)
        s.say("Opened Mail.")
        s.sendText("thanks")
        #expect(o.model.bubble != nil)  // a plain reply fades on its own
        o.model.requestConfirm(id: "c", summary: "open Safari", countdown: 30)
        o.model.say("You asked me to open Safari. Should I go ahead?")
        o.model.answerConfirm(true)
        #expect(o.model.bubble == nil)
    }

    // MARK: Careful

    @MainActor @Test func carefulHoldsTheNextStepAndStopDropsIt() {
        var c = SessionConfig()
        c.careful = true
        let s = ClientSession(config: c)
        s.actedAt = s.clock.now()
        s.queue = [WireCommand(cmdID: "next", line: "press a", mode: "dry-run")]
        s.pump()
        #expect(s.inFlight == nil && s.queue.count == 1 && s.busy)
        s.userStop()
        #expect(s.queue.isEmpty && !s.busy)
        // Off: it goes at once.
        s.resumeInput()
        s.careful = false
        s.queue = [WireCommand(cmdID: "next", line: "wait 1000", mode: "dry-run")]
        s.pump()
        #expect(s.inFlight?.cmd_id == "next")
        s.userStop()
    }

    // MARK: Voice player

    @Test func theVoicePlayerIsSafeWhileItsEngineIsStopped() {
        // As after a device change: these must not reach node.play().
        let p = VoicePlayer()
        p.flush()
        p.stop()
        p.flush()
        #expect(!p.engine.isRunning)
    }

    // MARK: Live after Stop

    @MainActor @Test func speakingToCloudLiveLiftsAStop() {
        let s = ClientSession(config: SessionConfig())
        func live(_ provider: String) {
            s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": .bool(true), "provider": .string(provider)]))
        }
        func speaks() { s.handle(Envelope(type: EventType.liveActivity, ts: 0, data: ["who": "user", "active": .bool(true)])) }
        live(LiveProviders.openAI)
        s.userStop()
        // The end of the sentence spoken before the click: still stopped.
        s.handle(Envelope(type: EventType.liveTranscript, ts: 0, data: ["role": "user", "text": "open Mail"]))
        #expect(s.stopped)
        speaks()
        #expect(!s.stopped)
        // On this Mac the brain says when a request is meant for Freefall: other talk lifts nothing.
        live(LiveProviders.local)
        s.userStop()
        speaks()
        #expect(s.stopped)
        #expect(ClientSession.liftsStop(stoppedFor: 3, speechStarted: false))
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
