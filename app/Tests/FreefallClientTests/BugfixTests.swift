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

    @Test func aStopEndsTheRunningCommand() throws {
        final class StopsAtThird: EventPoster {
            var log: [OSEvent] = []
            var onThird: () -> Void = {}
            func post(_ e: OSEvent, to target: PostTarget) throws {
                log.append(e)
                if log.count == 3 { onThird() }
            }
        }
        let poster = StopsAtThird()
        let ex = Executor(mode: .drive, poster: poster)
        poster.onThird = { ex.stopRunning() }
        let since = ex.stops
        let out = try #require(ex.run(since: since) { ex.execute(.drag(x1: 10, y1: 10, x2: 500, y2: 500), mapping: mapping) })
        #expect(!out.ok && poster.log.count == 3)
        #expect(ex.held.names == ["mouse_left"])  // the stop releases it
        #expect(ex.releaseAll() == ["mouse_left"] && poster.log.last?.kind == .mouseUp && ex.held.isEmpty)
        // Queued before the stop: never starts. Queued after it: runs.
        #expect(ex.run(since: since) { true } == nil)
        #expect(ex.run(since: ex.stops) { true } == true)
    }

    @Test func aLineBreakAtTheEndPressesReturnInAOneLineField() {
        #expect(Executor.beforeReturn("example.com\n") == "example.com" && Executor.beforeReturn("a\nb\r\n") == "a\nb")
        #expect(Executor.beforeReturn("\n") == "" && Executor.beforeReturn("a\nb") == nil && Executor.beforeReturn("") == nil)

        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        ex.typesIntoOneLine = { true }
        ex.textFieldFocused = { _ in true }
        let out = ex.execute(.type(text: "example.com\n"), mapping: mapping)
        #expect(out.ok && out.observed["return"] == "pressed")
        #expect(poster.log.map(\.0.kind) == [.unicode, .keyDown, .keyUp])
        #expect(poster.log.first?.0.text == "example.com" && poster.log.last?.0.key == "return")
        // A text area keeps its line break as text.
        poster.clear()
        ex.typesIntoOneLine = { false }
        #expect(ex.execute(.type(text: "Dear Ana,\n"), mapping: mapping).ok)
        #expect(poster.log.map(\.0.kind) == [.unicode] && poster.log.first?.0.text == "Dear Ana,\n")
    }

    @Test func returnAfterTypingIntoAnElementNeverReachesAnotherApp() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, targetApp: "FixtureApp", poster: poster)
        let typed = ExecOutcome(ok: true, via: "ax-insert", postedAt: 1)
        ex.targetIsFront = { true }
        ex.frontmostWait = 0.05
        ex.frontmostPID = { 999 }
        let refused = ex.returnInElement(after: typed, pid: 42, mapping: mapping) { ExecOutcome(ok: true, via: "stub-click") }
        #expect(!refused.ok && refused.error == "off_target_element" && poster.log.isEmpty)
        ex.frontmostPID = { 42 }
        let ok = ex.returnInElement(after: typed, pid: 42, mapping: mapping) {
            Issue.record("no click needed")
            return ExecOutcome(ok: true, via: "x")
        }
        #expect(ok.ok && ok.via == "ax-insert" && poster.log.map(\.0.kind) == [.keyDown, .keyUp])
    }

    @Test func openSaysWhetherTheAppCameToTheFront() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.resolveOpen = { _ in .app(path: "/nowhere/Example.app") }
        ex.openFrontWait = 0.05
        var opens = 0, comesAt = 1
        ex.performOpen = { _, _ in opens += 1; return nil }
        ex.isInFront = { _ in opens >= comesAt }
        var out = ex.execute(.open(target: "Example"), mapping: nil)
        #expect(out.ok && out.observed["front"] == "yes" && opens == 1)
        // macOS refused the first time: asked once more.
        (opens, comesAt) = (0, 2)
        out = ex.execute(.open(target: "Example"), mapping: nil)
        #expect(out.ok && out.observed["front"] == "yes" && opens == 2)
        // Refused again: it is open, and the brain is told it is not in front.
        (opens, comesAt) = (0, 99)
        out = ex.execute(.open(target: "Example"), mapping: nil)
        #expect(out.ok && out.observed["front"] == "no" && opens == 2)
        // With a target app Background opens it behind on purpose: nothing to report.
        let behind = Executor(mode: .background, targetApp: "Example", poster: RecordingPoster())
        behind.resolveOpen = { _ in .app(path: "/nowhere/Example.app") }
        behind.performOpen = { _, _ in nil }
        behind.isInFront = { _ in Issue.record("not asked"); return false }
        #expect(behind.execute(.open(target: "Example"), mapping: nil).observed["front"] == nil)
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

    @Test func anIdleOverlayStopsRedrawing() {
        let m = BuddyModel()
        let t0 = BuddyModel.now
        m.set(state: .idle, text: "")
        var redraws = 0
        let sub = m.objectWillChange.sink { redraws += 1 }
        defer { sub.cancel() }
        m.advance(pointer: .zero, now: t0 + 60)
        redraws = 0
        for i in 1...60 { m.advance(pointer: CGPoint(x: i, y: i), now: t0 + 60 + Double(i) / 60) }
        #expect(redraws == 0)
        m.micOpen = true
        m.setLabel("Listening")
        redraws = 0
        m.advance(pointer: .zero, now: t0 + 62)
        #expect(redraws > 0)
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

    @Test func stoppingDoesNotWaitForASlowCommand() {
        let s = session()
        let slow = DispatchSemaphore(value: 0)
        s.work.async { slow.wait() }  // an app that does not answer
        let t = s.clock.now()
        s.userInput(.interrupt)
        s.userInput(.killAll)
        #expect(s.clock.now() - t < 0.5 && s.stopped)
        slow.signal()
        s.work.sync {}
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

    @Test func everyFrameSaysWhichPartOfTheScreenItShows() {
        let d = DisplayGeometry(id: 1, x: -1280, y: 0, widthPt: 1280, heightPt: 720, scale: 2)
        let f = CapturedFrame(jpeg: Data(), seq: 1, ts: 0, width: 1280, height: 720, display: d)
        #expect(f.meta.region == [-1280, 0, 1280, 720])  // a whole display, maybe resized since the session began
    }

    @Test func aStaleClickIsLoggedWithItsFrame() {
        let s = session()
        var log: [String] = [], errors: [String?] = []
        s.events.log = { log.append($0) }
        s.events.commandDone = { _, out in errors.append(out.error) }
        func grid(_ v: UInt8) -> LumaGrid { LumaGrid(cells: Array(repeating: v, count: 256 * 160), cols: 256, rows: 160, width: 1280, height: 800) }
        let t = s.clock.now()
        s.history.record(seq: 4, ts: t - 5, changedRect: nil, grid: grid(10))
        s.history.record(seq: 9, ts: t, changedRect: [0, 0, 1280, 800], grid: grid(200))
        s.frames[4] = Mapping(shotW: 1280, shotH: 800, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1))
        s.queue = [WireCommand(cmdID: "c1", line: "click 640 400", frameSeq: 4, mode: "drive")]
        s.pump()
        #expect(errors == ["stale_target"])
        #expect(log.contains { $0.hasPrefix("stale: cmd c1 at 640,400 from frame 4, 5.0 s old; frame 9 changed [") })
    }

    @Test func privateModeWithoutAnAppActsOnNothing() {
        var cfg = SessionConfig()
        cfg.captureMode = .app
        cfg.mode = .background
        let s = ClientSession(config: cfg)
        #expect(s.backend(for: WireCommand(cmdID: "c1", line: "scroll 0 3", mode: "background")) == nil)
    }
}

@Suite struct ReplaceOldTextTests {
    /// Never acted on: the ids only stand for a field here.
    let field = AXNode.application(pid: 1), other = AXNode.application(pid: 2)

    func keys(_ p: RecordingPoster) -> [String] {
        p.log.compactMap { e, _ in e.kind == .keyDown ? e.key : e.kind == .unicode ? "text" : nil }
    }

    @Test func typedKeysReplaceTheTextOfTheFieldJustFocused() {
        // Bench: a date field read 2026-12-222026-12-23 after `press #N` and `type`.
        let p = RecordingPoster(), e = Executor(mode: .drive, poster: p)
        e.typesIntoOneLine = { false }
        e.textFieldFocused = { _ in true }
        e.focusedNode = { _ in field }
        e.replaceOnType = field
        #expect(e.execute(.type(text: "2026-12-23"), mapping: nil).ok)
        #expect(keys(p) == ["cmd", "a", "text"] && e.held.isEmpty)
        // Only the very next text: more of it goes on from there.
        #expect(e.execute(.type(text: "!"), mapping: nil).ok)
        #expect(keys(p) == ["cmd", "a", "text", "text"])
    }

    @Test func nothingIsSelectedOutsideTheField() {
        let p = RecordingPoster(), e = Executor(mode: .drive, poster: p)
        e.typesIntoOneLine = { false }
        e.textFieldFocused = { _ in true }
        e.focusedNode = { _ in other }  // the focus moved
        e.replaceOnType = field
        #expect(e.execute(.type(text: "x"), mapping: nil).ok)
        #expect(keys(p) == ["text"])
        // Another command in between: the text is added as before.
        e.focusedNode = { _ in field }
        e.replaceOnType = field
        _ = e.execute(.press(keys: ["tab"]), mapping: nil)
        #expect(e.execute(.type(text: "x"), mapping: nil).ok)
        #expect(keys(p) == ["text", "tab", "text"])
    }

    @Test func aFieldThatRefusesANewValueIsSelectedFirst() {
        let e = Executor(mode: .background, poster: RecordingPoster())
        e.axTypeSettleTimeout = 0.02
        e.axTypeSleep = { _ in }
        var value = "old", all = false
        func make(selectable: Bool) -> Executor.AXTextField {
            Executor.AXTextField(readValue: { value }, isSettable: { $0 == kAXSelectedTextAttribute },
                                 set: { _, v in value = all ? v : value + v; return true },
                                 selectAll: { all = selectable; return selectable })
        }
        // Not selectable either: nothing is added, the typed keys do it.
        #expect(e.axType("new", field: make(selectable: false), planned: [], replace: true) == nil && value == "old")
        #expect(e.axType("new", field: make(selectable: true), planned: [], replace: true)?.ok == true && value == "new")
    }
}

@Suite struct OpenedAppKeysTests {
    func executor(_ p: RecordingPoster) -> Executor {
        let e = Executor(mode: .background, poster: p)
        e.preferAX = false
        e.openFrontWait = 0.05
        e.typesIntoOneLine = { false }
        e.focusedNode = { _ in nil }
        e.strokeFor = { "abcdefghijklmnopqrstuvwxyz1234567890 =".contains($0) ? KeyStroke(code: 0) : $0 == "*" ? KeyStroke(code: 28, flags: 0x20000) : nil }
        e.performOpen = { _, _ in nil }
        e.isInFront = { _ in true }
        e.resolveOpen = { .app(path: "/Applications/\($0).app") }
        return e
    }

    @Test func anAppIsKnownByItsBundleIDWhereverItRunsFrom() {
        // Live run: Safari opens from /Applications and runs from a cryptex.
        let cryptex = "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app"
        #expect(Executor.isSameApp(path: cryptex, id: "com.apple.Safari", asPath: "/Applications/Safari.app") { "com.apple.Safari" })
        #expect(!Executor.isSameApp(path: cryptex, id: "com.apple.Safari", asPath: "/Applications/TextEdit.app") { "com.apple.TextEdit" })
        #expect(!Executor.isSameApp(path: nil, id: nil, asPath: "/Applications/Safari.app") { nil })
        #expect(Executor.isSameApp(path: "/Applications/Old.app", id: nil, asPath: "/Applications/Old.app") { nil })
    }

    @Test func keysAfterAnOpenNeverReachTheAppBeforeIt() {
        // Live run: Cmd+N meant for Safari made a document in TextEdit.
        let p = RecordingPoster(), e = executor(p)
        e.pidOfOpenedApp = { $0.contains("TextEdit") ? 41 : nil }
        #expect(e.execute(.open(target: "TextEdit"), mapping: nil).ok)
        #expect(e.execute(.press(keys: ["cmd", "n"]), mapping: nil).ok)
        #expect(!p.log.isEmpty && p.log.allSatisfy { $0.1 == .process(41) })
        p.clear()
        #expect(e.execute(.open(target: "Safari"), mapping: nil).observed["running"] == "no")
        for c in [Command.press(keys: ["cmd", "n"]), .type(text: "hello")] {
            let out = e.execute(c, mapping: nil)
            #expect(!out.ok && out.error == Executor.openedNothingError)
        }
        #expect(p.log.isEmpty)
        // An app that is still starting is waited for.
        var asked = 0
        e.pidOfOpenedApp = { _ in asked += 1; return asked > 2 ? 42 : nil }
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        #expect(e.execute(.press(keys: ["cmd", "n"]), mapping: nil).ok)
        #expect(!p.log.isEmpty && p.log.allSatisfy { $0.1 == .process(42) })
        // An open that fails leaves no app to type into either.
        p.clear()
        e.performOpen = { _, _ in "open_failed" }
        #expect(!e.execute(.open(target: "Mail"), mapping: nil).ok)
        #expect(!e.execute(.type(text: "hello"), mapping: nil).ok && p.log.isEmpty)
    }

    @Test func textWithoutATextFieldIsTypedKeyByKey() {
        // Live run: `type "12 * 34 ="` left only the 1 in Calculator.
        let p = RecordingPoster(), e = executor(p)
        e.pidOfOpenedApp = { _ in 42 }
        #expect(e.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(e.execute(.type(text: "12 * 34 ="), mapping: nil).ok)
        #expect(p.log.filter { $0.0.kind == .keyDown }.compactMap(\.0.text).joined() == "12 * 34 =")
        #expect(p.log.filter { $0.0.kind == .keyUp }.count == 9 && e.held.isEmpty)
        #expect(p.log.filter { $0.0.kind == .sleep && $0.0.ms > 0 }.count == 8)  // one between two keys
        // Capitals take Shift; a character without a key stays text.
        p.clear()
        #expect(e.execute(.type(text: "Aé"), mapping: nil).ok)
        #expect(p.log.map(\.0.kind) == [.keyDown, .keyUp, .sleep, .unicode])
        #expect(p.log.first?.0.key == "a" && p.log.first?.0.flags == Keys.flags(for: ["shift"]) && p.log.last?.0.text == "é")
        // Long text stays fast.
        p.clear()
        #expect(e.execute(.type(text: String(repeating: "a", count: 400)), mapping: nil).ok)
        #expect(p.log.allSatisfy { $0.0.kind == .unicode })
    }

    @Test func driveTypesKeyByKeyOnlyWithoutATextField() {
        let p = RecordingPoster(), e = executor(p)
        e.mode = .drive
        e.frontmostPID = { 42 }
        #expect(e.execute(.type(text: "3 * 4 ="), mapping: nil).ok)
        #expect(p.log.filter { $0.0.kind == .keyDown }.compactMap(\.0.text).joined() == "3 * 4 =")
        #expect(p.log.allSatisfy { $0.1 == .system } && e.held.isEmpty)
        p.clear()
        e.textFieldFocused = { $0 == 42 }
        #expect(e.execute(.type(text: "3 * 4 ="), mapping: nil).ok)
        #expect(p.log.map(\.0.kind) == [.unicode])
    }
}

@Suite struct BrainAddressTests {
    @Test func stopCancelsNothingWhenNothingRuns() {
        let b = BrainProcess()
        b.stop()
        #expect(!b.running && b.endpoint == nil)
    }
}
