import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Regression tests for the December 2026 bug hunt in the Mac app.
@Suite struct ExecutorBugfixTests {
    let mapping = Mapping(shotW: 1000, shotH: 1000, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1))

    @Test func driveKeysNeedTheTargetInFront() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, targetApp: "FixtureApp", poster: poster)
        var front = false
        ex.targetIsFront = { front }
        ex.frontmostWait = 0.05
        for c in [Command.type(text: "secret"), .press(keys: ["return"])] {
            let out = ex.execute(c, mapping: mapping)
            #expect(!out.ok && out.error?.hasPrefix("off_target_window: ") == true)
        }
        #expect(poster.log.isEmpty && ex.held.isEmpty)
        front = true
        #expect(ex.execute(.press(keys: ["return"]), mapping: mapping).ok)
        // It comes forward a moment after a click in it.
        var asked = 0
        ex.targetIsFront = { asked += 1; return asked > 2 }
        ex.frontmostWait = 1
        #expect(ex.execute(.type(text: "hi"), mapping: mapping).ok)
        ex.targetIsFront = { front }
        // The whole screen is shared: any app may take the keys.
        front = false
        ex.restrictClicksToTarget = false
        #expect(ex.execute(.press(keys: ["return"]), mapping: mapping).ok)
    }

    @Test func aPressThatTimesOutWasStillIssued() {
        #expect(AXNode.issued(.success) && AXNode.issued(.cannotComplete))
        #expect(!AXNode.issued(.actionUnsupported) && !AXNode.issued(.invalidUIElement))
    }

    @Test func clicksAndFocusKeysForgetTheClickedField() {
        #expect(Executor.movesFocus(.click(x: 1, y: 1, button: .left, count: 1)))
        #expect(Executor.movesFocus(.press(keys: ["tab"])) && Executor.movesFocus(.press(keys: ["shift", "tab"])))
        #expect(!Executor.movesFocus(.press(keys: ["cmd", "a"])) && !Executor.movesFocus(.type(text: "x")))
    }
}

@Suite struct OverlayBugfixTests {
    @Test func talkingWhileAQuestionWaitsDoesNotAnswerIt() {
        let m = BuddyModel()
        var answers: [Bool] = []
        m.onConfirm = { _, ok in answers.append(ok) }
        m.requestConfirm(id: "c1", summary: "Go ahead?", countdown: 30)
        m.setUnlessAsking(.listening)
        m.setUnlessAsking(.thinking)
        m.setUnlessAsking(.done)
        #expect(m.state == .waiting && m.confirm != nil && answers.isEmpty)
        m.answerConfirm(true)
        #expect(answers == [true])
        m.setUnlessAsking(.listening)
        #expect(m.state == .listening)
    }

    @Test func listeningWithTheMicClosedIsIdle() {
        let m = BuddyModel()
        m.setLabel("Working")
        m.setLabel("Listening")
        #expect(m.state == .idle && m.labelText.isEmpty)
        m.showError("No model key")
        m.setLabel("Listening")
        #expect(m.state == .error && m.labelText == "No model key")
        m.micOpen = true
        m.setLabel("Listening")
        #expect(m.state == .listening)
    }

    @Test func theReviewPauseKeepsThePill() {
        #expect(BuddyState(label: "Sending in 3 s") == .working)
        #expect(BuddyState(label: "Deleting in 3 s") == .working)
        let m = BuddyModel()
        m.setLabel("Sending in 3 s")
        #expect(m.labelText == "Sending in 3 s")
    }
}

@Suite struct SessionBugfixTests {
    func session(_ mode: InputMode = .drive) -> ClientSession {
        var cfg = SessionConfig()
        cfg.mode = mode
        cfg.driveConsent = true
        cfg.captureEnabled = false
        return ClientSession(config: cfg)
    }

    func label(_ text: String) throws -> Envelope {
        Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string(text)])
    }

    @Test func movingTheMouseCancelsAPendingSend() throws {
        let s = session()
        var log: [String] = []
        s.events.log = { log.append($0) }
        s.handle(try label("Sending in 3 s"))
        #expect(s.reviewing)
        s.userInput(.interrupt)
        #expect(!s.reviewing)
        #expect(log.contains { $0.hasPrefix("nack user-input") })
    }

    @Test func commandsWaitWhileTheUserIsStillBusy() {
        let s = session()
        s.tookOverAt = s.clock.now()
        s.queue = [WireCommand(cmdID: "c1", line: "wait 1", mode: "drive")]
        s.pump()
        #expect(s.inFlight == nil && s.queue.isEmpty)  // refused, not run
        s.resumeInput()  // a new request is not a takeover
        #expect(s.tookOverAt == nil)
    }

    @Test func modesThatActNeedTheEscStop() {
        #expect(ClientSession.needsInputTap(.drive) && ClientSession.needsInputTap(.background))
        #expect(!ClientSession.needsInputTap(.dryRun) && !ClientSession.needsInputTap(.guide))
    }

    @Test func framesFromAGoneLayoutAreRefused() {
        let s = session()
        s.frameSeq = 7
        s.forgetLayout()
        var results: [(String, String?)] = []
        s.events.commandDone = { c, out in results.append((c.cmd_id, out.error)) }
        s.queue = [WireCommand(cmdID: "c1", line: "click 10 10", frameSeq: 7, mode: "drive")]
        s.pump()
        #expect(results.count == 1 && results.first?.1 == "stale_target")
    }

    @Test func privateModeWithoutAnAppActsOnNothing() {
        var cfg = SessionConfig()
        cfg.captureMode = .app
        cfg.mode = .background
        let s = ClientSession(config: cfg)
        #expect(s.backend(for: WireCommand(cmdID: "c1", line: "scroll 0 3", mode: "background")) == nil)
    }
}

@Suite struct BrainAddressTests {
    @Test func stopCancelsNothingWhenNothingRuns() {
        let b = BrainProcess()
        b.stop()
        #expect(!b.running && b.endpoint == nil)
    }
}
