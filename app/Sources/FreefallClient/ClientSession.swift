import AppKit
import Foundation
import FreefallCore
import SwiftUI

public struct SessionConfig {
    public var brainURL = URL(string: Freefall.defaultBrainURL)!
    /// Token of the brain the app started (BrainProcess.token); nil for any other brain.
    public var brainToken: String?
    /// Background (acting, pointer untouched) by default; Dry-run on request.
    public var mode: InputMode = .background
    public var driveConsent = false
    public var targetApp: String?
    /// `screen` (default): stream the whole display. `app`: Private mode.
    public var captureMode: CaptureMode = .defaultMode
    /// Ask before sending, deleting, paying or entering credentials. Off: never ask.
    public var confirmations = true
    /// Settings > Safety > Permissions. nil: not sent (older behaviour).
    public var permissions: PermissionMode? = nil
    public var capture = CaptureOptions()
    /// Private mode with a target app: frames, element tables, AX answers and
    /// the reported frontmost app stay limited to that app.
    public var isPrivate: Bool { captureMode.guardsFrames(targetApp: targetApp) }
    public var captureEnabled = true
    /// Without an overlay (freefall-client), confirmations are answered by this policy.
    public var autoConfirm: Bool? = nil
    public var staleMs: Double = 1500
    public var flyBeforeActing = true
    /// Wait for the screen to settle after every step (Settings > General > Careful).
    public var careful = false
    /// Stop a running command when the user touches the mouse or keyboard.
    /// nil = by mode: on for drive and dry-run, off for background (the user
    /// keeps working while Freefall acts inside another app; Esc twice still
    /// stops everything).
    public var interruptOnUserInput: Bool? = nil
    /// Guide never acts, so the user's own clicks (following the pointer)
    /// never stop it.
    public var interruptsOnInput: Bool { interruptOnUserInput ?? (mode != .background && mode != .guide) }
    /// How much pointer motion counts as a takeover (Settings > Safety).
    /// Applies in Drive and Dry-run; Background keeps Standard.
    public var pointerTolerance: PointerTolerance = .standard
    public var takeoverTolerance: PointerTolerance { pointerTolerance.effective(for: mode) }
    /// Live mode: play the agent's voice (brain -> client PCM). Off in the app:
    /// Freefall never speaks while Live listens. Only `freefall-client --speak` turns it on.
    public var speakLive = false
    /// Spoken `say` lines (Settings > Voice). nil = silent (freefall-client default).
    public var speech: SpeechSettings?
    /// The OpenAI key for the optional cloud voice, read only when it is picked.
    public var speechKey: () -> String? = { nil }
    public init() {}
}

/// Where Guide showed something, in global points (for logs and tests).
public struct GuideMark: Equatable, Sendable {
    public var kind: String  // point | circle | arrow | highlight | clear
    public var point: CGPoint?
    public var rect: CGRect?
    public var label: String?
    public init(kind: String, point: CGPoint? = nil, rect: CGRect? = nil, label: String? = nil) {
        self.kind = kind
        self.point = point
        self.rect = rect
        self.label = label
    }
}

/// What the UI (or freefall-client) hears about. All callbacks run on the main queue.
public struct SessionEvents {
    public var log: (String) -> Void = { _ in }
    public var connected: (SessionCreated) -> Void = { _ in }
    public var disconnected: (String) -> Void = { _ in }
    public var label: (LabelUpdated) -> Void = { _ in }
    public var task: (TaskUpdated) -> Void = { _ in }
    public var clock: (ClockReport) -> Void = { _ in }
    public var say: (String) -> Void = { _ in }
    public var error: (ErrorEvent) -> Void = { _ in }
    public var commandDone: (WireCommand, ExecOutcome) -> Void = { _, _ in }
    public var safety: (SafetyEvent, Bool) -> Void = { _, _ in }  // (event, finished)
    public var frame: (CapturedFrame) -> Void = { _ in }
    public var liveState: (LiveState) -> Void = { _ in }
    public var liveTranscript: (LiveTranscript) -> Void = { _ in }
    public var liveActivity: (LiveActivity) -> Void = { _ in }
    public var agentNotice: (AgentNotice) -> Void = { _ in }
    /// Esc twice (the kill switch): everything stopped. The app ends the session.
    public var killSwitch: () -> Void = {}
    public var axQuery: (AXQuery, Int, Double) -> Void = { _, _, _ in }  // (query, elements, ms)
    /// A point or ink line was shown on the overlay.
    public var guide: (GuideMark) -> Void = { _ in }
    public init() {}
}

/// The client half of PROTOCOL.md: streams frames up, runs commands down,
/// acknowledges every line, NACKs on user input, releases held input on stop.
public final class ClientSession {
    public let config: SessionConfig
    public var events = SessionEvents()
    public let clock = SessionClock()
    public let executor: Executor
    public let connection: BrainConnection
    public let overlay: OverlayController?
    public private(set) var sessionID: String?
    /// Marks wait to be cleared instead of fading (`notes_stay` in the brain's config).
    var notesStay = false
    public private(set) var busy = false
    public private(set) var stopped = false {
        didSet { if stopped { stoppedAt = clock.now() } }
    }
    private var stoppedAt = 0.0
    var capturer: ScreenCapturer?
    var tap: UserInputTap?
    var history: FrameHistory
    var frames: [UInt32: Mapping] = [:]
    var latest: Mapping?
    private let simulation = Executor(mode: .dryRun)
    private var generation = UUID()

    func backend(for command: WireCommand) -> Executor? {
        guard !stopped else { return nil }
        // Private mode with no app picked shares nothing and acts on nothing.
        if config.captureMode == .app, config.targetApp == nil, command.mode != InputMode.dryRun.rawValue { return nil }
        if command.mode == InputMode.dryRun.rawValue { return simulation }
        guard command.mode == config.mode.rawValue,
              config.mode != .drive || config.driveConsent else { return nil }
        return executor
    }

    var queue: [WireCommand] = []
    /// See SessionConfig.careful; may change while the session runs.
    public var careful: Bool
    /// When the last command that acted on an app was done (session clock).
    var actedAt: Double?
    var inFlight: WireCommand?
    let work = DispatchQueue(label: "freefall.exec")
    let axWork = DispatchQueue(label: "freefall.ax")
    public private(set) var live: LiveState?
    /// The microphone is muted while Live stays on (`muteLive`).
    public private(set) var micMuted = false
    lazy var voice = VoicePlayer()
    var lastState: ClientState?
    /// The display capture moved to; nil until it follows the user to another one.
    var captureDisplay: CGDirectDisplayID?
    var follow = DisplayFollow()
    /// The task the brain runs now, and its last label (both from its events).
    var runningTask: String?
    var brainState: BuddyState = .idle
    var stateTimer: Timer?
    /// Fades marks whose window scrolled, moved or went behind another.
    var markWatch = MarkWatch()
    /// When the last command that acted on an app ended (session clock).
    var lastCommandAt = -Double.infinity

    /// Speaks `say` lines; nil = silent. Replaceable (tests use a fake).
    public var speaker: SpeechEngine?

    public init(config: SessionConfig, overlay: OverlayController? = nil) {
        self.config = config
        self.overlay = overlay
        careful = config.careful
        executor = Executor(mode: config.mode, targetApp: config.targetApp, clock: clock)
        executor.restrictClicksToTarget = config.captureMode.restrictsClicks(targetApp: config.targetApp)
        simulation.targetApp = config.targetApp  // element commands check the target even in dry-run
        connection = BrainConnection(url: config.brainURL, token: config.brainToken)
        history = FrameHistory(staleMs: config.staleMs)
        if let s = config.speech { setSpeech(s, key: config.speechKey) }
    }

    /// Swap the voice (Settings > Voice changed): stops the old one first.
    public func setSpeech(_ settings: SpeechSettings?, key: () -> String?) {
        speaker?.stop()
        speaker = settings.flatMap { Speech.make($0, openAIKey: key) }
        if let cloud = speaker as? OpenAISpeech {
            cloud.onError = { [weak self] m in DispatchQueue.main.async { self?.events.log(m) } }
        }
    }

    /// Silence now (talk shortcut, Esc). Queued lines are dropped too.
    public func stopSpeaking() { speaker?.stop() }

    /// One Esc: stop talking and wipe the drawings. Esc twice still stops everything.
    func escapePressed() {
        stopSpeaking()
        overlay?.model.clearInk()
    }

    // MARK: - Lifecycle

    public func start() {
        KeyboardLayout.shared.warmUp()
        connection.onOpen = { [weak self] in self?.opened() }
        connection.onEvent = { [weak self] in self?.handle($0) }
        connection.onMedia = { [weak self] m in
            guard let self, m.kind == .voice, self.config.speakLive, !self.stopped else { return }
            self.voice.play(m.payload)
        }
        connection.onClose = { [weak self] why in
            self?.events.disconnected(why)
            self?.close()
        }
        // Connect only after the takeover tap is installed in drive mode.
        let t = UserInputTap(clock: clock)
        t.tolerance = config.takeoverTolerance
        let interrupts = config.interruptsOnInput
        t.agentBusy = { [weak self] in
            guard let self, interrupts else { return false }
            // Also in the pause before a send, and after a takeover, so the
            // session knows whether the user is still busy.
            return self.busy || !self.executor.held.isEmpty || self.reviewing || self.tookOverAt != nil
        }
        t.onDecision = { [weak self] d, _ in
            DispatchQueue.main.async { self?.userInput(d) }
        }
        t.onEscape = { [weak self] in
            DispatchQueue.main.async { self?.escapePressed() }
        }
        t.onScroll = { [weak self] e in  // the tap runs on the main run loop
            guard let self, let x = e.x, let y = e.y else { return }
            self.marksScrolled(at: CGPoint(x: x, y: y), dx: e.dx, dy: e.dy, ours: false)
        }
        if !t.start() {
            if Self.needsInputTap(config.mode) {  // it acts for real: Esc must be able to stop it
                events.disconnected("Allow Accessibility or Input Monitoring for Freefall in System Settings, so Esc can stop it")
                return
            }
            events.log("input tap unavailable; user takeover detection is off")
        }
        tap = t
        connection.connect()
        overlay?.model.onStop = { [weak self] in self?.userStop() }
        overlay?.model.onConfirm = { [weak self] id, ok in
            self?.tookOverAt = nil  // moving to the button and clicking it is an answer, not a takeover
            self?.send(EventType.confirmReply, ConfirmReply(confirmID: id, approved: ok))
        }
        installCrashRelease()
    }

    /// Modes that act on the Mac never run without the Esc stop. Guide and
    /// Dry-run act on nothing, so they may.
    static func needsInputTap(_ mode: InputMode) -> Bool { mode == .drive || mode == .background }

    public func close() {
        stopped = true
        connection.onEvent = nil
        connection.onOpen = nil
        connection.onClose = nil
        halt(nack: nil)
        work.sync {}  // the app may quit next: nothing stays held down
        appObservers.forEach { NSWorkspace.shared.notificationCenter.removeObserver($0) }
        appObservers.removeAll()
        if let o = screenObserver { NotificationCenter.default.removeObserver(o) }
        screenObserver = nil
        capturing = true  // no more retries
        closed = true
        captureRetry?.invalidate()
        capturer?.stop()
        frameWindow.reset()
        tap?.stop()
        overlay?.model.clearInk()  // Esc and "clear" cannot reach the marks any more
        stateTimer?.invalidate()
        if let m = overlay?.model, m.state != .error { m.set(state: .idle) }  // "Working" must not outlive the session
        connection.close()
    }

    func opened() {
        frameWindow.reset()
        let displays = Displays.all().map(Displays.info)
        let create = SessionCreate(displays: displays, mode: config.mode, inputBackend: executor.inputBackend, targetApp: config.targetApp,
                                   capture: config.captureMode, confirmations: config.confirmations,
                                   permissions: config.permissions)
        var data = (try? JSONValue.from(create)) ?? [:]
        if case .object(var o) = data {
            o["drive_consent"] = .bool(config.driveConsent)
            data = .object(o)
        }
        connection.send(Envelope(type: EventType.sessionCreate, ts: clock.now(), data: data))
        events.log("connected to brain, mode \(config.mode.rawValue)")
        if config.captureEnabled { startCapture() }
        stateTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            self?.followDisplay()
            self?.checkMarks()
            self?.publishState()
        }
    }

    func startCapture() {
        captureRun = UUID()
        let run = captureRun
        let c = ScreenCapturer(options: configCapture(), clock: clock) { [weak self] f in
            DispatchQueue.main.async {
                guard let self, self.captureRun == run else { return }  // from a capture since replaced
                self.sendFrame(f)
            }
        }
        c.onLog = { [weak self] m in DispatchQueue.main.async { self?.events.log(m) } }
        c.onError = { [weak self, weak c] e in
            DispatchQueue.main.async {
                guard let self else { return }
                self.events.log(e)
                if e.contains("target app exited"), self.capturer === c { self.capturing = false }
            }
        }
        c.onStreamEnded = { [weak self, weak c] byUser in
            DispatchQueue.main.async {
                guard let self, self.capturer === c, !self.closed else { return }
                if byUser {  // the user ended screen sharing: do not start it again
                    self.sharingEnded = true
                    self.userStop()  // nothing may act on a screen it cannot see
                    self.overlay?.model.showError("Screen sharing was stopped")
                    return
                }
                // Without frames the brain would keep acting on the last picture.
                self.capturing = false
                self.forgetLayout()
                self.retryCaptureLater()
            }
        }
        capturer = c
        capturing = true
        Task {
            do { try await c.start() } catch {
                await MainActor.run {
                    guard self.capturer === c else { return }  // replaced meanwhile
                    self.capturing = false
                    self.events.log("capture failed: \(error.localizedDescription)")
                    self.retryCaptureLater()
                }
            }
        }
        watchTargetApp()
        watchDisplays()
    }

    /// The user ended screen sharing from macOS: capture stays off for this session.
    var sharingEnded = false
    var screenObserver: NSObjectProtocol?
    /// The running capture: frames of an earlier one that are still on their way are dropped.
    var captureRun = UUID()
    /// Frames up to this number were taken with a display layout that is gone.
    var staleLayoutSeq: UInt32 = 0

    /// A new resolution or display arrangement: the running capture still maps
    /// with the old one, so clicks would land in the wrong place. Start again.
    func watchDisplays() {
        guard screenObserver == nil else { return }
        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self, !self.closed, self.capturing, !self.sharingEnded, let c = self.capturer,
                  !Displays.all().contains(c.fullDisplay) else { return }
            self.events.log("capture: the display changed, starting again")
            self.forgetLayout()
            c.stop()
            self.startCapture()
        }
    }

    /// Nothing may be clicked from the frames so far: their mapping is gone.
    func forgetLayout() {
        staleLayoutSeq = frameSeq
        latest = nil
    }

    /// False when target-app capture refused (app not on screen yet) or the
    /// bound process exited.
    var capturing = false
    var closed = false
    var captureRetry: Timer?
    var captureRetries = 0

    /// Capture failed (most often Screen Recording not granted yet, or the
    /// grant belongs to an earlier build): try again every few seconds, so
    /// granting it in System Settings starts frames without a reconnect.
    func retryCaptureLater() {
        guard !closed, !sharingEnded, captureRetries < 120 else { return }
        captureRetries += 1
        captureRetry?.invalidate()
        captureRetry = Timer.scheduledTimer(withTimeInterval: 5, repeats: false) { [weak self] _ in
            guard let self, !self.closed, self.connection.isOpen, !self.capturing else { return }
            // Without the grant, starting capture makes macOS show its
            // permission prompt again: only check, silently, and wait.
            guard CGPreflightScreenCaptureAccess() else {
                self.captureRetries -= 1  // waiting for the grant costs no attempt
                self.retryCaptureLater()
                return
            }
            self.capturer?.stop()
            self.events.log("capture: retrying (\(self.captureRetries))")
            self.startCapture()
        }
    }
    var appObservers: [NSObjectProtocol] = []

    /// Private mode: when the target app launches (or relaunches) after the
    /// session started, or the user switches Space, try capture again. Each
    /// start() binds to the new process instance (pid + start time) from scratch.
    func watchTargetApp() {
        guard config.isPrivate, appObservers.isEmpty else { return }
        let ws = NSWorkspace.shared.notificationCenter
        let retry: (Notification) -> Void = { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                guard let self, self.connection.isOpen, !self.capturing, !self.sharingEnded else { return }
                self.capturer?.stop()
                self.events.log("capture: retrying target app")
                self.startCapture()
            }
        }
        appObservers = [
            ws.addObserver(forName: NSWorkspace.didLaunchApplicationNotification, object: nil, queue: .main, using: retry),
            ws.addObserver(forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main, using: retry),
            // Its exit is otherwise noticed only while encoding a frame, and a
            // closed app sends none, so the relaunch would be ignored.
            ws.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { [weak self] n in
                guard let self, let a = n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                      let pid = self.capturer?.bound?.pid, a.processIdentifier == pid else { return }
                self.capturer?.stop()
                self.capturing = false
            },
        ]
    }

    func configCapture() -> CaptureOptions {
        var o = config.capture
        if o.targetApp == nil { o.targetApp = config.targetApp }
        o.mode = config.captureMode
        // Screen mode: the display the user is working on (followDisplay's
        // choice while that display is there, else the pointer's).
        if o.mode == .screen {
            if let id = captureDisplay, Displays.all().contains(where: { $0.id == id }) {
                o.displayID = id
            } else if let d = Displays.containing(Displays.pointer) {
                o.displayID = d.id
            }
        }
        return o
    }

    /// Nothing runs or is about to: capture may move to another display.
    var canMoveCapture: Bool {
        !busy && inFlight == nil && queue.isEmpty && executor.held.isEmpty && runningTask == nil
            && ![BuddyState.thinking, .working, .waiting].contains(brainState)
    }

    /// Move capture to the display the user settled on (DisplayFollow). Every
    /// frame keeps its own mapping (`frames`), so a line written against a
    /// frame of the old display still lands there, or is refused as stale.
    func followDisplay() {
        // A frame from the current display has arrived: capture is up, and it
        // has caught up with the last move.
        guard config.captureMode == .screen, capturing, let c = capturer, let shown = latest?.display.id,
              shown == c.options.displayID else { return }
        let displays = Displays.all()
        guard displays.count > 1 else { return }
        func display(_ p: CGPoint) -> UInt32? { displays.first { $0.contains(p.x, p.y) }?.id }
        let front = Apps.frontmost.flatMap { app -> UInt32? in
            guard app.processIdentifier != ProcessInfo.processInfo.processIdentifier,
                  let w = ScreenCapturer.windowBounds(pid: app.processIdentifier).first(where: { $0.w >= 100 && $0.h >= 100 })
            else { return nil }
            return display(CGPoint(x: w.x + w.w / 2, y: w.y + w.h / 2))
        }
        let pointer = OwnWindows.hasTheUser() ? nil : display(Displays.pointer)
        guard let next = follow.next(current: shown, pointer: pointer, front: front, idle: canMoveCapture, now: clock.now()) else { return }
        events.log("capture: moving to display \(next)")
        captureDisplay = next
        c.stop()
        startCapture()
    }

    // MARK: - Outgoing

    func send<T: Encodable>(_ type: String, _ payload: T) {
        guard let data = try? JSONValue.from(payload) else { return }
        connection.send(Envelope(type: type, session: sessionID, ts: clock.now(), data: data))
    }

    public func resumeInput() {
        stopped = false
        tookOverAt = nil  // this input is a request, not a takeover
        tap?.resetKillSwitch()
    }

    /// Cloud Live has no `addressed` event: the model acts on what it hears. So
    /// after the Stop button, speech that began after it lifts the stop. The
    /// words still arriving from before it do not.
    static func liftsStop(stoppedFor: Double, speechStarted: Bool) -> Bool {
        speechStarted || stoppedFor > 2
    }

    func cloudLiveHeard(speechStarted: Bool) {
        guard stopped, let provider = live?.provider, !LiveProviders.isLocal(provider),
              Self.liftsStop(stoppedFor: clock.now() - stoppedAt, speechStarted: speechStarted) else { return }
        resumeInput()
    }

    public func sendText(_ text: String) {
        resumeInput()
        overlay?.model.dismissQuestion()
        send(EventType.inputTextAppend, ["text": text])
    }

    /// Nothing before the brain's session.created: it closes a socket whose
    /// first message is not session.create.
    public func sendAudio(_ chunk: Data, seq: UInt32) {
        guard sessionID != nil else { return }
        connection.send(media: MediaFrame(kind: .pcm16, ts: clock.now(), seq: seq, payload: chunk))
    }

    /// Push to talk released. Carries the pointer at that moment, so a spoken
    /// "click" (an instant command) lands where the user points. Typed text
    /// carries none: the pointer is then on the popover, not on the app.
    public func endAudio() {
        guard sessionID != nil else { return }
        overlay?.model.dismissQuestion()  // what was just said answers it
        let p = Displays.pointer
        send(EventType.inputAudioEnd, ["pointer": ClientState.Point(x: Double(p.x).rounded(), y: Double(p.y).rounded())])
    }

    public func taskAction(_ type: String, id: String) { send(type, ["task_id": id]) }

    /// Start the always-on live session (voice + screen). Audio then goes to
    /// the live model continuously via `sendAudio`; no `endAudio` needed.
    public func startLive(provider: String? = nil, muted: Bool = false) {
        stopped = false
        tap?.resetKillSwitch()
        if muted { muteLive(true) }
        send(EventType.liveStart, LiveStart(provider: provider))
    }

    /// Mute or unmute the microphone; Live stays on. The brain drops the
    /// sentence being spoken, and takes audio sent while muted as push to talk.
    public func muteLive(_ muted: Bool) {
        micMuted = muted
        send(EventType.liveMute, LiveMute(muted: muted))
    }

    public func stopLive() {
        send(EventType.liveStop, [String: String]())
        voice.flush()
    }

    func answerAX(_ q: AXQuery) {
        // A session with a target app answers about that target only (in
        // Private mode, the process the capture is bound to); the query's own
        // `app` is ignored.
        let target = config.targetApp ?? q.app
        let bound = config.isPrivate ? capturer?.bound : nil
        let mapping = latest
        let t0 = Date()
        axWork.async { [weak self] in
            let app = AXSearch.app(target: target, bound: bound)
            let (name, els) = AXSearch.elements(of: app, mapping: mapping)
            let wins = AXSearch.windowRects(of: app, mapping: mapping)
            DispatchQueue.main.async {
                guard let self else { return }
                self.send(EventType.axResult, AXResult(queryID: q.query_id, app: name, elements: els, windows: wins,
                                                          frame: mapping.map { [$0.shotW, $0.shotH] }))
                self.events.axQuery(q, els.count, Date().timeIntervalSince(t0) * 1000)
            }
        }
    }

    /// At most two frames on the socket at once; while it is full only the
    /// newest waits (FrameSendWindow), so a slow brain never plans on a
    /// screen that sat in a send queue.
    var frameWindow = FrameSendWindow<CapturedFrame>(limit: 2)

    /// Frames are numbered per session, not per capturer: the brain refuses a
    /// number it has passed, so a restarted capture must carry on counting.
    var frameSeq: UInt32 = 0

    func sendFrame(_ frame: CapturedFrame) {
        guard connection.isOpen else { return }
        captureRetries = 0
        frameSeq &+= 1
        var f = frame
        f.seq = frameSeq
        if let now = frameWindow.offer(f) { transmit(now) }
    }

    func transmit(_ f: CapturedFrame) {
        guard connection.isOpen, !stopped else {
            frameWindow.reset()
            return
        }
        connection.send(media: MediaFrame(kind: .jpeg, ts: f.ts, seq: f.seq, payload: f.jpeg)) { [weak self] in
            guard let self, let next = self.frameWindow.completed() else { return }
            self.transmit(next)
        }
        send(EventType.mediaFrameMeta, f.meta)
        history.record(seq: f.seq, ts: f.ts, changedRect: f.changedRect, grid: f.grid)
        frames[f.seq] = f.mapping
        if frames.count > history.capacity, let oldest = frames.keys.min() { frames[oldest] = nil }
        latest = f.mapping
        events.frame(f)
        latestSeq = f.seq
        if emptyReads >= 4 { emptyReads = 0 }
        refreshElements(seq: f.seq, mapping: f.mapping)
    }

    // MARK: element tables (ax.elements)

    var tables = ElementTableStore<AXNode>()
    var lastTable: (id: String, entries: [ElementEntry<AXNode>], size: [Int])?
    var readingElements = false
    var emptyReads = 0  // in a row, on the whole screen
    var latestSeq: UInt32 = 0
    var pendingElements: (seq: UInt32, mapping: Mapping)?
    public private(set) var elementReads: [Double] = []  // ms per table read, for logs and benches

    /// After each frame, read the target app's element table for it and send
    /// it when it changed (else a short `unchanged` note, so the brain knows
    /// the table it has still holds for this frame). With a target app the
    /// table holds that app's elements and nothing else (in Private mode, of
    /// the process instance the capture is bound to). On the whole screen it
    /// is the app in front, as far as the frame shows it: from the picture
    /// alone a local model missed the Format menu and Calculator's keys (Mac
    /// test). One read at a time; the newest frame waiting goes next.
    func refreshElements(seq: UInt32, mapping: Mapping) {
        let front = config.targetApp == nil
        guard !stopped, !(front && config.captureMode == .app) else { return }
        let bound = capturer?.bound
        if config.isPrivate && bound == nil { return }
        if readingElements {
            pendingElements = (seq, mapping)
            return
        }
        readingElements = true
        let target = config.targetApp
        let own = ProcessInfo.processInfo.processIdentifier
        // Watching costs little: without a task, a read rests three times as long as it took.
        let rest = front && runningTask == nil ? min(2, 3 * (elementReads.last ?? 0) / 1000) : 0
        axWork.asyncAfter(deadline: .now() + rest) { [weak self] in
            let t0 = Date()
            let app = AXSearch.app(target: target, bound: bound)
            let read = ElementReader.table(of: app, mapping: mapping, limit: front ? 100 : ElementOrdering.defaultLimit, front: front)
            // Another app came forward during the read: this table is not what the frame shows.
            let now = front ? Apps.frontmost?.processIdentifier : nil
            let moved = now.map { $0 != own && $0 != app?.processIdentifier } ?? false
            let entries = moved ? [] : read.entries, truncated = !moved && read.truncated
            let ms = Date().timeIntervalSince(t0) * 1000
            DispatchQueue.main.async {
                guard let self else { return }
                self.readingElements = false
                self.elementReads.append(ms)
                if self.elementReads.count > 200 { self.elementReads.removeFirst(100) }
                self.publishTable(seq: seq, mapping: mapping, entries: entries, truncated: truncated)
                if let next = self.pendingElements {
                    self.pendingElements = nil
                    self.refreshElements(seq: next.seq, mapping: next.mapping)
                } else if front, entries.isEmpty, self.emptyReads < 4 {
                    // An app that just opened answers late, and a still screen sends no new frame.
                    self.emptyReads += 1
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                        guard let self, !self.readingElements, self.latestSeq == seq else { return }
                        self.refreshElements(seq: seq, mapping: mapping)
                    }
                }
                if !entries.isEmpty { self.emptyReads = 0 }
            }
        }
    }

    func publishTable(seq: UInt32, mapping: Mapping, entries: [ElementEntry<AXNode>], truncated: Bool) {
        guard connection.isOpen else { return }
        let size = [mapping.shotW, mapping.shotH]
        // A window closed and opened again looks the same, but its old elements are gone.
        if let last = lastTable, last.size == size, ElementOrdering.sameTable(last.entries, entries),
           zip(last.entries, entries).allSatisfy({ CFEqual($0.ref.element, $1.ref.element) }) {
            send(EventType.axElements, AXElements(table: last.id, frameSeq: seq, frame: size, elements: nil, unchanged: true))
            return
        }
        let id = tables.add(entries)
        lastTable = (id, entries, size)
        send(EventType.axElements, AXElements(table: id, frameSeq: seq, frame: size, elements: entries.map(\.info),
                                              truncated: truncated ? true : nil))
    }

    /// The frontmost app name the brain may see (it goes into the planner's
    /// context): in Private mode only the target's own name, never another
    /// app's; on the whole screen, whichever app is in front.
    static func reportedFrontmost(name: String?, pid: pid_t?, hasTarget: Bool, targetPID: pid_t?) -> String? {
        guard hasTarget else { return name }
        guard let pid, let targetPID, pid == targetPID else { return nil }
        return name
    }

    func publishState() {
        let front = Apps.frontmost
        let p = Displays.pointer
        guard !busy else { return }
        let targetPID = config.targetApp.flatMap { t in capturer?.bound?.pid ?? ScreenCapturer.targetProcess(t)?.processIdentifier }
        let frontName = Self.reportedFrontmost(name: front?.localizedName, pid: front?.processIdentifier,
                                               hasTarget: config.captureMode == .app, targetPID: targetPID)
        let s = ClientState(held: executor.held.names, frontmostApp: frontName, pointerX: p.x.rounded(), pointerY: p.y.rounded())
        // Only on change, and the pointer only coarsely, to keep traffic low.
        var coarse = s
        coarse.pointer = .init(x: (p.x / 50).rounded() * 50, y: (p.y / 50).rounded() * 50)
        guard coarse != lastState else { return }
        if lastState == nil || lastState?.frontmost_app != s.frontmost_app {
            // Nil also stands for another app in Private mode: its name stays out of the log.
            events.log("client.state: frontmost_app \(s.frontmost_app ?? "not reported")")
        }
        lastState = coarse
        var data = (try? JSONValue.from(s)) ?? [:]
        if case .object(var o) = data {
            o["drive_consent"] = .bool(config.driveConsent)
            data = .object(o)
        }
        connection.send(Envelope(type: EventType.clientState, session: sessionID, ts: clock.now(), data: data))
    }

    // MARK: - Incoming

    func handle(_ env: Envelope) {
        switch env.type {
        case EventType.sessionCreated:
            if let c = try? env.payload(SessionCreated.self) {
                sessionID = c.session
                notesStay = c.notes_stay ?? false
                events.connected(c)
            }
        case EventType.labelUpdated:
            if let l = try? env.payload(LabelUpdated.self) {
                reviewing = BuddyState.isReview(l.label)
                if l.label == "Listening" { tookOverAt = nil }  // nothing runs any more
                if l.label == "Paused" || l.label == "Listening" { halt(nack: nil) }
                brainState = BuddyState(label: l.label)
                // Muted, the companion rests instead of saying "Listening".
                if micMuted && l.label == "Listening" { overlay?.model.set(state: .idle) }
                else { overlay?.model.setLabel(l.label, detail: l.detail) }
                events.label(l)
            }
        case EventType.commands:
            if let c = try? env.payload(CommandsEvent.self) {
                queue += c.cmds.map { var w = $0; if w.frame_seq == nil { w.frame_seq = c.frame_seq }; return w }
                pump()
            }
        case EventType.safetyStarted, EventType.safetyFinished:
            if let s = try? env.payload(SafetyEvent.self) {
                events.safety(s, env.type == EventType.safetyFinished)
                if s.outcome == "block" { overlay?.model.showError(s.reason.map { String($0.prefix(40)) } ?? "Blocked for safety") }
            }
        case EventType.confirmRequest:
            if let r = try? env.payload(ConfirmRequest.self) { confirm(r) }
        case EventType.inkDraw:
            if let i = try? env.payload(InkDraw.self) { ink(i) }
        case EventType.say:
            if let s = try? env.payload(SayEvent.self) { say(s.text) }
        case EventType.taskUpdated:
            if let t = try? env.payload(TaskUpdated.self) {
                // The brain sends its whole list again, old finished tasks
                // included: only the one that was running is news.
                if t.state == "active" {
                    if t.task_id != runningTask { overlay?.model.dismissQuestion() }  // a new request
                    runningTask = t.task_id
                    activeTask = t.task_id
                } else if t.task_id == runningTask { runningTask = nil }
                if t.state == "done", t.task_id == activeTask {
                    activeTask = nil
                    if overlay?.model.state != .error { overlay?.model.setUnlessAsking(.done) }
                }
                events.task(t)
            }
        case EventType.axQuery:
            if let q = try? env.payload(AXQuery.self) { answerAX(q) }
        case EventType.liveState:
            if let l = try? env.payload(LiveState.self) {
                live = l.on ? l : nil
                if !l.on { voice.flush() }
                overlay?.model.set(state: l.on && !micMuted ? .listening : .idle)
                if let e = l.error { overlay?.model.showError(e) }
                events.liveState(l)
            }
        case EventType.liveTranscript:
            if let t = try? env.payload(LiveTranscript.self) {
                if t.role == "user", !t.text.isEmpty { cloudLiveHeard(speechStarted: false) }
                if t.role == "user" { overlay?.model.transcript(t.text) } else { overlay?.model.say(t.text, typed: false) }
                events.liveTranscript(t)
            }
        case EventType.liveActivity:
            if let a = try? env.payload(LiveActivity.self) {
                if a.interrupted == true {
                    voice.flush()
                    stopSpeaking()  // the user talked over Freefall: silence it at once
                }
                // A new hands-free request: frames and commands flow again
                // after a stop, as they do when the user presses to talk.
                if a.addressed == true {
                    resumeInput()
                    overlay?.model.dismissQuestion()
                }
                if a.who == "user", a.active { cloudLiveHeard(speechStarted: true) }
                if a.who == "user", a.active, !busy, !micMuted { overlay?.model.setUnlessAsking(.listening) }
                events.liveActivity(a)
            }
        case EventType.agentNotice:
            if let n = try? env.payload(AgentNotice.self) { events.agentNotice(n) }
        case EventType.clockReport:
            if let c = try? env.payload(ClockReport.self) { events.clock(c) }
        case EventType.error:
            if let e = try? env.payload(ErrorEvent.self) {
                overlay?.model.showError(e.message)
                events.error(e)
            }
        default:
            events.log("unhandled event \(env.type)")
        }
    }

    func confirm(_ r: ConfirmRequest) {
        if let o = overlay {
            let summary = r.isReadBack ? "Go ahead: \(r.summary)?" : r.summary
            // The brain's own countdown: it waits exactly this long for the answer.
            o.model.requestConfirm(id: r.confirm_id, summary: summary, countdown: r.countdown_s)
        } else {
            let ok = config.autoConfirm ?? false
            events.log("confirmation \(ok ? "approved" : "denied") by --confirm policy")
            send(EventType.confirmReply, ConfirmReply(confirmID: r.confirm_id, approved: ok))
        }
    }

    /// Note where each new mark points, and forget the ones that are gone.
    /// Reads the windows only when there is a new one.
    func anchorMarks() {
        guard let o = overlay else { return }
        let now = BuddyModel.now
        // Marks already fading are not taken up again.
        let live = o.model.ink.filter { $0.place != nil && $0.until > now + $0.fade }
        markWatch.keep(Set(live.map(\.id)))
        let new = live.filter { !markWatch.watches($0.id) }
        guard !new.isEmpty else { return }
        let windows = MarkWindows.current()
        for i in new {
            guard let p = i.place else { continue }
            markWatch.drawn(i.id, x: Double(p.x), y: Double(p.y), windows: windows, now: clock.now())
        }
    }

    /// Every 0.5 s with the state timer; does nothing without marks.
    func checkMarks() {
        guard !markWatch.isEmpty else { return }
        anchorMarks()
        guard !markWatch.isEmpty else { return }
        let now = clock.now()
        overlay?.model.fadeInk(markWatch.windowsNow(MarkWindows.current(), ours: now - lastCommandAt <= MarkWatch.grace, now: now))
    }

    func marksScrolled(at p: CGPoint, dx: Double, dy: Double, ours: Bool) {
        guard !markWatch.isEmpty else { return }
        let gone = markWatch.scrolled(x: Double(p.x), y: Double(p.y), dx: dx, dy: dy, ours: ours, now: clock.now())
        if !gone.isEmpty { overlay?.model.fadeInk(gone) }
    }

    /// A command ran: it may have moved windows, and a scroll moved what marks
    /// sit on. (The tap skips Freefall's own events, and never sees the ones
    /// Background mode posts to a process.)
    func marksAfter(_ c: Command, _ out: ExecOutcome) {
        guard out.ok, !["noop", "overlay", "dry-run", "ax-read"].contains(out.via) else { return }
        lastCommandAt = clock.now()
        if case .scroll(_, _, let dx, let dy) = c, let p = out.cursor {
            marksScrolled(at: p, dx: Double(dx), dy: Double(dy), ours: true)
        }
    }

    func ink(_ i: InkDraw) {
        defer { anchorMarks() }
        if i.shape == "clear" {
            overlay?.model.clearInk()
            return
        }
        guard !stopped, let o = overlay, let m = latest else { return }
        let life = Double(i.ttl_ms ?? 1200) / 1000, until = BuddyModel.now + life
        let stays = life >= BuddyModel.closableAfter
        if i.shape == "path" {
            let pts = Self.points(i.params["points"]).map { p in
                let g = m.toGlobal(p.x, p.y)
                return CGPoint(x: g.x, y: g.y)
            }
            guard pts.count > 1 else { return }
            let xs = pts.map(\.x), ys = pts.map(\.y)
            let box = CGRect(x: xs.min()!, y: ys.min()!, width: xs.max()! - xs.min()!, height: ys.max()! - ys.min()!)
            o.model.draw(.init(shape: "path", rect: box, color: Self.inkColor(i.color) ?? Theme.Palette.canopy, until: until,
                               clip: inkClip(m), closable: stays, points: pts))
            return
        }
        if i.shape == "panel" {
            // The whole display, not the shared window: panels keep their place
            // when the window moves.
            let a = Self.area(m)
            let d = Displays.containing(CGPoint(x: a.midX, y: a.midY)) ?? Displays.main
            let whole = CGRect(x: d.x, y: d.y, width: d.widthPt, height: d.heightPt)
            o.model.draw(.init(shape: "panel", rect: whole, color: Self.inkColor(i.color) ?? Theme.Palette.canopy,
                               until: until, text: i.params["text"]?.string, side: i.params["side"]?.string ?? "right",
                               closable: stays, title: i.params["title"]?.string))
            return
        }
        let x = i.params["x"]?.double ?? 0, y = i.params["y"]?.double ?? 0
        let w = i.params["w"]?.double ?? i.params["r"].map { ($0.double ?? 10) * 2 } ?? 40
        let h = i.params["h"]?.double ?? w
        let a = m.toGlobal(x, y), b = m.toGlobal(x + w, y + h)
        let color = Self.inkColor(i.color) ?? Theme.Palette.canopy
        o.model.draw(.init(shape: i.shape, rect: CGRect(x: a.x, y: a.y, width: b.x - a.x, height: b.y - a.y), color: color,
                           until: until, text: i.params["text"]?.string,
                           clip: inkClip(m), size: i.params["size"]?.string, side: i.params["side"]?.string,
                           closable: stays))
    }

    /// `[[x, y], ...]`; anything else in the list is skipped.
    static func points(_ v: JSONValue?) -> [(x: Double, y: Double)] {
        guard case .array(let items)? = v else { return [] }
        return items.compactMap { item in
            guard case .array(let p) = item, p.count == 2, let x = p[0].double, let y = p[1].double else { return nil }
            return (x: x, y: y)
        }
    }

    /// `#rrggbb` from the brain (callout colours), else nil (the theme colour).
    static func inkColor(_ hex: String?) -> Color? {
        guard let h = hex, h.count == 7, h.hasPrefix("#"), let v = UInt32(h.dropFirst(), radix: 16) else { return nil }
        return Color(red: Double((v >> 16) & 0xFF) / 255, green: Double((v >> 8) & 0xFF) / 255, blue: Double(v & 0xFF) / 255)
    }

    /// A `say` line: the bubble always; the voice only without Live. While
    /// Live listens, the microphone would hear Freefall's own voice and take
    /// it for a new request (the same action ran several times), so it shows
    /// what it would say and stays quiet. A cloud Live model's words arrive as
    /// a transcript and show the same way.
    func say(_ text: String) {
        overlay?.model.say(text)
        if live == nil, !stopped { speaker?.speak(text) }
        events.say(text)
    }

    /// Where ink may land: the target app's windows (the process the capture
    /// is bound to), else the frame's area. Global points.
    func inkClip(_ m: Mapping?) -> [CGRect]? {
        if config.targetApp != nil {
            guard let pid = capturer?.bound?.pid else { return m.map { [Self.area($0)] } ?? [] }
            return ScreenCapturer.windowBounds(pid: pid).map { CGRect(x: $0.x, y: $0.y, width: $0.w, height: $0.h) }
        }
        return m.map { [Self.area($0)] }
    }

    static func area(_ m: Mapping) -> CGRect {
        CGRect(x: m.display.x, y: m.display.y, width: m.display.widthPt, height: m.display.heightPt)
    }

    /// Point and ink lines: what they show, in global points (pure, testable).
    static func mark(for c: Command, mapping m: Mapping?, area: CGRect? = nil, at center: CGPoint? = nil) -> GuideMark? {
        func g(_ x: Int, _ y: Int) -> CGPoint? { m.map { let p = $0.toGlobal(Double(x), Double(y)); return CGPoint(x: p.x, y: p.y) } }
        switch c {
        case .pointAt(let x, let y, let label):
            guard let p = g(x, y) else { return nil }
            return GuideMark(kind: "point", point: p, rect: CGRect(origin: p, size: .zero), label: label)
        case .pointElement(_, let label):
            guard let p = center else { return nil }
            return GuideMark(kind: "point", point: p, rect: area ?? CGRect(origin: p, size: .zero), label: label)
        case .circle(let x, let y, let r):
            guard let mm = m, let p = g(x, y) else { return nil }
            let rad = Double(r) * mm.display.widthPt / Double(mm.shotW)
            return GuideMark(kind: "circle", point: p, rect: CGRect(x: p.x - rad, y: p.y - rad, width: 2 * rad, height: 2 * rad))
        case .arrow(let x1, let y1, let x2, let y2):
            guard let a = g(x1, y1), let b = g(x2, y2) else { return nil }
            return GuideMark(kind: "arrow", point: b, rect: CGRect(origin: a, size: CGSize(width: b.x - a.x, height: b.y - a.y)))
        case .highlight(let x, let y, let w, let h):
            guard let a = g(x, y), let b = g(x + w - 1, y + h - 1) else { return nil }
            return GuideMark(kind: "highlight", rect: CGRect(x: a.x, y: a.y, width: b.x - a.x, height: b.y - a.y))
        case .clearInk:
            return GuideMark(kind: "clear")
        default:
            return nil
        }
    }

    /// Draw a point or ink line. The overlay flies, the real pointer never moves.
    func show(_ c: Command, mapping: Mapping?, outcome out: ExecOutcome) {
        guard let mark = Self.mark(for: c, mapping: mapping, area: out.area, at: out.cursor) else { return }
        events.guide(mark)
        guard let o = overlay else { return }
        defer { anchorMarks() }
        let until = BuddyModel.now + (notesStay ? BuddyModel.stayInkSeconds : BuddyModel.guideInkSeconds)
        let stay = notesStay, group = UUID()
        let color = Theme.Palette.canopy
        let clip = inkClip(mapping)
        switch mark.kind {
        case "clear":
            o.model.clearInk()
        case "point":
            if let p = mark.point { o.model.point(to: p) }
            if let label = mark.label, !label.isEmpty, let r = mark.rect {
                o.model.draw(.init(shape: "label", rect: r, color: color, until: until, text: label, closable: stay, group: group))
            }
            if let r = mark.rect, r.width > 2, r.height > 2 {  // an element: outline it too
                o.model.draw(.init(shape: "highlight", rect: r, color: color, until: until, clip: clip, closable: stay, group: group))
            }
        case "arrow":
            if let r = mark.rect, let p = mark.point {
                o.model.draw(.init(shape: "arrow", rect: CGRect(origin: r.origin, size: .zero), color: color, until: until, end: p, clip: clip, closable: stay, group: group))
            }
        default:
            if let r = mark.rect { o.model.draw(.init(shape: mark.kind, rect: r, color: color, until: until, clip: clip, closable: stay, group: group)) }
        }
    }

    // MARK: - Commands

    static func staleNote(_ id: String, _ s: FrameHistory.Stale, point: (x: Int, y: Int)) -> String {
        "stale: cmd \(id) at \(point.x),\(point.y) from frame \(s.seq), \(String(format: "%.1f", s.age)) s old; "
            + "frame \(s.latest) changed \(s.changed.map { "\($0)" } ?? "an unknown area")"
    }

    /// Run queued commands one at a time; acknowledge each.
    func pump() {
        guard inFlight == nil, !queue.isEmpty else { return }
        if let t = tookOverAt {
            if clock.now() - t < Self.takeoverQuiet {
                // The user is still typing or moving the mouse: refuse, and
                // the brain waits again (session.py pause_for_user).
                halt(nack: .userInput)
                return
            }
            tookOverAt = nil
        }
        if careful {
            let changed = history.entries.last { $0.changedRect?.isEmpty != true }?.ts
            let wait = StepPace.wait(now: clock.now(), acted: actedAt, changed: changed)
            if wait > 0 {
                busy = true  // a step is pending: a takeover or Stop drops it from the queue
                DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in self?.pump() }
                return
            }
        }
        let cmd = queue.removeFirst()
        inFlight = cmd
        busy = true
        guard let backend = backend(for: cmd) else {
            finish(cmd, ExecOutcome(ok: false, error: "mode_unavailable", via: "none"))
            return
        }
        let ticket = generation
        let mapping = cmd.frame_seq.flatMap { frames[$0] } ?? latest
        let parsed = CommandParser.parse(cmd.line, width: mapping?.shotW, height: mapping?.shotH)
        guard let p = parsed, let command = p.command else {
            var reason = "unparsed"
            if case .rejected(let r)? = parsed?.result { reason = r }
            finish(cmd, ExecOutcome(ok: false, error: "bad_command: \(reason)", via: "none"))
            return
        }
        if command.element != nil {
            runElement(cmd, command, backend: backend, ticket: ticket)
            return
        }
        if command.point != nil, let seq = cmd.frame_seq, seq <= staleLayoutSeq {
            events.log("stale: cmd \(cmd.cmd_id) from frame \(seq): the display layout changed after frame \(staleLayoutSeq)")
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        if let pt = command.point, let s = history.staleness(seq: cmd.frame_seq, now: clock.now(), point: pt) {
            events.log(Self.staleNote(cmd.cmd_id, s, point: pt))
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        // Never block the serial input queue (and therefore Stop) on a wait.
        if case .wait(let ms) = command {
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(ms)) { [weak self] in
                guard let self, self.generation == ticket else { return }
                self.finish(cmd, ExecOutcome(ok: true, via: "noop", postedAt: self.clock.now()))
            }
            return
        }
        if command.isShow {
            // Point and ink: the executor checks the mode (and posts nothing),
            // then the overlay shows it; the ack does not wait for the flight.
            let out = backend.execute(command, mapping: mapping)
            if out.ok { show(command, mapping: mapping, outcome: out) }
            finish(cmd, out)
            return
        }
        // The Drop flies to the target first; the action fires on landing.
        var target: CGPoint?
        if let pt = command.point, let m = mapping {
            let g = m.toGlobal(Double(pt.x), Double(pt.y))
            target = CGPoint(x: g.x, y: g.y)
        }
        let run = { [weak self] in
            guard let self, self.generation == ticket else { return }
            let since = backend.stops
            self.work.async {
                guard let out = backend.run(since: since, {
                    backend.run(eventsOnly: cmd.events_only == true) { backend.execute(command, mapping: mapping) }
                }) else { return }  // stopped before it started
                DispatchQueue.main.async {
                    self.marksAfter(command, out)
                    if self.generation == ticket { self.finish(cmd, out) }
                }
            }
        }
        if let o = overlay, let t = target, config.flyBeforeActing {
            o.model.fly(to: t) { run() }
        } else {
            run()
        }
    }

    /// What the brain gets for one command: `error` and `observed` only,
    /// never `localNote`.
    /// `press #N` and friends: resolve N in the table the brain named, then
    /// re-read and act on the executor's queue (never on the main thread).
    func runElement(_ cmd: WireCommand, _ command: Command, backend: Executor, ticket: UUID) {
        guard let ref = cmd.element, ref.n == command.element, let entry = tables.lookup(table: ref.table, n: ref.n) else {
            // An unknown or dropped table: the brain replans on a newer one.
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        let mapping = latest
        let run = { [weak self] in
            guard let self, self.generation == ticket else { return }
            let since = backend.stops
            self.work.async {
                guard let out = backend.run(since: since, {
                    backend.run(eventsOnly: cmd.events_only == true) {
                        backend.executeElement(command, node: entry.ref, expected: entry.snapshot, mapping: mapping, frame: cmd.frame_seq)
                    }
                }) else { return }
                DispatchQueue.main.async {
                    self.marksAfter(command, out)
                    guard self.generation == ticket else { return }
                    if out.ok, command.isShow { self.show(command, mapping: mapping, outcome: out) }
                    self.finish(cmd, out)
                }
            }
        }
        if let o = overlay, let c = entry.snapshot.center, config.flyBeforeActing, !command.isShow {
            o.model.fly(to: CGPoint(x: c.x, y: c.y)) { run() }
        } else {
            run()
        }
    }

    func commandResult(_ cmd: WireCommand, _ out: ExecOutcome) -> CommandResult {
        var obs = out.observedJSON
        if case .object(var o) = obs, !out.planned.isEmpty, config.mode == .dryRun {
            o["planned"] = .array(out.planned.prefix(12).map { .string($0.describe) })
            obs = .object(o)
        }
        return CommandResult(cmdID: cmd.cmd_id, ok: out.ok, at: out.postedAt ?? clock.now(), error: out.error, observed: obs)
    }

    func finish(_ cmd: WireCommand, _ out: ExecOutcome) {
        guard inFlight?.cmd_id == cmd.cmd_id else { return }  // NACKed meanwhile
        inFlight = nil
        busy = !queue.isEmpty
        if out.ok, !["noop", "overlay", "dry-run", "ax-read"].contains(out.via) { actedAt = clock.now() }
        send(EventType.commandResults, CommandResults(results: [commandResult(cmd, out)]))
        // The local note may name another app: log and show it, never send it.
        // While the model may see Freefall the pill can land in a frame, so
        // it then shows the error without the name.
        if let note = out.localNote {
            events.log("cmd \(cmd.cmd_id): \(note)")
            if let o = overlay { o.model.showError(o.visibleToCapture ? "Blocked by another app" : note) }
        }
        events.commandDone(cmd, out)
        if !queue.isEmpty {
            DispatchQueue.main.async { [weak self] in self?.pump() }
        }
    }

    // MARK: - Stop paths

    /// The task the overlay says "Done" for.
    var activeTask: String?
    /// The brain is counting down before a send or a delete. No command runs
    /// then, but the user's input must still cancel it.
    var reviewing = false
    /// The user took over (Drive, Dry-run): when they last touched anything.
    var tookOverAt: Double?
    /// How long the input must be quiet before commands run again; the brain
    /// waits as long before it carries on.
    static let takeoverQuiet = 1.5

    func userInput(_ d: InputArbiter.Decision) {
        switch d {
        case .ignore: return
        case .interrupt:
            // Keys already on their way up are no reason to stop again.
            let acting = busy || reviewing || (releasing == 0 && !executor.held.isEmpty)
            tookOverAt = clock.now()
            if acting { halt(nack: .userInput) }
        case .killAll:
            halt(nack: .escape)
            stopped = true
            overlay?.model.set(state: .paused, text: "Stopped")
            events.killSwitch()
        }
    }

    public func userStop() {
        overlay?.model.dismissQuestion()
        stopped = true
        halt(nack: .escape)
    }

    /// Stops whose release still waits for the running command to end.
    private var releasing = 0

    /// Cancel pending work, release held input, tell the brain. Never waits
    /// for the running command: a slow app would otherwise block the main
    /// thread, and with it the second Esc.
    func halt(nack scope: NackScope?) {
        let ids = ([inFlight] + queue.map { Optional($0) }).compactMap { $0?.cmd_id }
        queue.removeAll()
        let wasReviewing = reviewing
        reviewing = false
        if scope == .escape {
            voice.flush()
            escapePressed()
        }
        inFlight = nil
        busy = false
        generation = UUID()
        simulation.stopRunning()
        executor.stopRunning()
        let released = releasing == 0 ? executor.held.names : []  // going up now
        releasing += 1
        work.async { [simulation, executor, weak self] in
            simulation.releaseAll()
            executor.releaseAll()
            DispatchQueue.main.async { self?.releasing -= 1 }
        }
        guard let scope else { return }
        if !ids.isEmpty || scope == .escape || !released.isEmpty || wasReviewing {
            send(EventType.inputNack, InputNack(scope: scope, cmdIDs: ids, released: released))
            events.log("nack \(scope.rawValue) cmds=\(ids) released=\(released)")
        }
    }

    /// Release held keys and buttons if the process dies with them down.
    func installCrashRelease() {
        ClientSession.current = self
        atexit { ClientSession.current?.executor.releaseAll() }
        for sig in [SIGINT, SIGTERM, SIGHUP] {
            signal(sig) { s in
                ClientSession.current?.executor.releaseAll()
                signal(s, SIG_DFL)
                raise(s)
            }
        }
    }

    nonisolated(unsafe) static weak var current: ClientSession?
}
