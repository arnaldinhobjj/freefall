import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// What happened when one command ran.
public struct ExecOutcome: Sendable {
    public var ok: Bool
    public var error: String?
    /// How it was done: "ax-press", "ax-focus", "ax-insert", "ax-value", "ax-confirm", "pid-events",
    /// "hid-events", "dry-run", "virtual", "noop".
    public var via: String
    /// Session-clock time when the OS event (or AX call) was issued.
    public var postedAt: Double?
    /// AX read-back and other facts for `computer.command.results.observed`.
    public var observed: [String: String]
    /// The OS events this command maps to (always filled, also in dry-run).
    public var planned: [OSEvent]
    /// Global point the companion should fly to, if any.
    public var cursor: CGPoint?
    /// For the user only (client log, pill), never sent to the brain: may
    /// name other apps, e.g. "Blocked by Slack".
    public var localNote: String?
    /// `point #N`: the element's frame now (global points), for the overlay.
    /// Local only, never sent.
    public var area: CGRect?

    public init(ok: Bool, error: String? = nil, via: String, postedAt: Double? = nil, observed: [String: String] = [:],
                planned: [OSEvent] = [], cursor: CGPoint? = nil)
    {
        self.ok = ok
        self.error = error
        self.via = via
        self.postedAt = postedAt
        self.observed = observed
        self.planned = planned
        self.cursor = cursor
    }

    public var observedJSON: JSONValue {
        var o: [String: JSONValue] = ["via": .string(via)]
        for (k, v) in observed { o[k] = .string(v) }
        return .object(o)
    }
}

/// Runs parsed commands in one of three modes.
///
/// * dry-run: plans OS events, posts nothing.
/// * background: AX first (press, focus, insert text, confirm), else
///   `CGEventPostToPid` to the target app; the real pointer never moves.
/// * drive: real `CGEventPost` to the HID stream (moves the pointer).
///
/// Tracks held keys and buttons and releases them on stop, NACK or crash.
/// Every posted event carries `Freefall.eventTag`.
public final class Executor {
    public var mode: InputMode
    /// App name or bundle id to aim background input at; nil = the app under the point.
    public var targetApp: String?
    public let poster: EventPoster
    public let clock: SessionClock
    /// Changed on the session's input queue, read from the main thread too.
    public private(set) var held: HeldState {
        get { lock.lock(); defer { lock.unlock() }; return _held }
        set { lock.lock(); defer { lock.unlock() }; _held = newValue }
    }
    private var _held = HeldState()
    private let lock = NSLock()
    /// How often `stopRunning` was called. A command carries the count it was
    /// queued at; once they differ it posts nothing more.
    public var stops: Int { lock.lock(); defer { lock.unlock() }; return _stops }
    private var _stops = 0
    /// The count the running command was queued at (input queue only).
    private var runningSince: Int?
    /// A stop came while the running command was at work (input queue only).
    private var stopped: Bool { runningSince.map { $0 != stops } ?? false }
    /// Our own pid, never targeted.
    let ownPID = ProcessInfo.processInfo.processIdentifier
    /// Where the last pid-targeted command went (keyboard follows the last click).
    public private(set) var lastPID: pid_t?
    /// The last `open` left no running app to send keys to (Background). Keys
    /// are refused until a click or another `open`: the app before it is not
    /// the one meant (Mac test: Cmd+N meant for Safari reached TextEdit).
    var openedNothing = false
    /// Background mode tries AX before events. Off = always CGEventPostToPid.
    public var preferAX = true
    /// OS events actually posted (not planned), for proofs and tests.
    public private(set) var postedCount = 0
    /// Element focused by the last background click, used by `type`.
    var lastFocused: AXNode?
    /// A one-line field Freefall itself just clicked into (Background) or
    /// focused by its number (`press #N`, `focus #N`, `type #N`): the next
    /// `type` replaces what it holds, as a real click in an address bar
    /// selects it all. Mac test: the old URL plus the new text went to Google.
    var replaceOnType: AXNode?
    /// The field the last command, a `type #N`, typed into, and the frame that
    /// line was written for: a second one in the same turn goes on with the text.
    var typedLast: (node: AXNode, frame: UInt32?)?
    /// The element with the keyboard focus in an app. Replaceable in tests.
    var focusedNode: (pid_t) -> AXNode? = { AXNode.application(pid: $0).focused }
    /// Whether the focus of an app is in a text field. Replaceable in tests.
    lazy var textFieldFocused: (pid_t) -> Bool = { [unowned self] in self.focusedNode($0)?.isText ?? false }
    /// Drive mode with a target app refuses clicks that would land on another
    /// app's window. Sessions set this from the capture mode: on in Private
    /// mode, off when the whole screen is shared (the agent may act on any window).
    public var restrictClicksToTarget = true
    /// Drive mode with a target app: every on-screen window that can take the
    /// click now, front to back, marked when the target owns it; nil when the
    /// target is not running. Replaceable in tests.
    public lazy var windowStack: () -> [StackedWindow]? = { [unowned self] in
        guard let name = self.targetApp, let pid = Apps.find(name)?.processIdentifier else { return nil }
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        let own = OwnWindows.snapshot()
        return Self.clickStack(info, target: pid, own: self.ownPID, ownClickThrough: own.clickThrough, ownTakingClicks: own.takingClicks)
    }

    /// The windows a HID click can land on, front to back, from
    /// CGWindowListCopyWindowInfo rows (already front to back, all layers):
    /// floating panels, banners, the Dock, menus and popovers count like any
    /// window, so another app's on top of the target blocks the point. Rows
    /// with alpha 0 are dropped. Freefall's own windows are dropped only when
    /// they ignore mouse events (`ownClickThrough`, by window number), and
    /// the parts of those that still take clicks (`ownTakingClicks`, Quartz
    /// global points) go on top as blocking.
    static func clickStack(_ info: [[String: Any]], target pid: pid_t, own: pid_t,
                           ownClickThrough: Set<Int>, ownTakingClicks: [CGRect]) -> [StackedWindow] {
        var out = ownTakingClicks.map {
            StackedWindow(x: Double($0.minX), y: Double($0.minY), w: Double($0.width), h: Double($0.height), isTarget: false, owner: "Freefall")
        }
        for w in info {
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
            if owner == own, let n = (w[kCGWindowNumber as String] as? NSNumber)?.intValue, ownClickThrough.contains(n) { continue }
            out.append(StackedWindow(x: Double(b["X"] ?? 0), y: Double(b["Y"] ?? 0), w: Double(b["Width"] ?? 0), h: Double(b["Height"] ?? 0),
                                     isTarget: owner == pid && owner != own, owner: w[kCGWindowOwnerName as String] as? String))
        }
        return out
    }
    /// The `off_target_window` error line for the brain, plus a note for the
    /// user only. Another app's name never goes to the brain or a model: the
    /// error says just "blocked by another app's window", and the owner's name
    /// (kCGWindowOwnerName; "Window Server" for the menu bar) goes into the
    /// local note for the client log and the pill.
    static func offTarget(app: String, blocker: StackedWindow?) -> (error: String, localNote: String?) {
        guard let blocker else {
            return ("off_target_window: that point is not on a visible part of \(app)'s windows (a gap or the border "
                + "around them); aim inside a visible part of the app", nil)
        }
        let name = blocker.owner.flatMap { $0.isEmpty ? nil : $0 }
        return ("off_target_window: blocked by another app's window", name.map { "Blocked by \($0)" } ?? "Blocked by another window")
    }

    /// The real pointer (Quartz points), where a press without a point lands.
    public var pointerLocation: () -> (x: Double, y: Double) = {
        let p = CGEvent(source: nil)?.location ?? .zero
        return (Double(p.x), Double(p.y))
    }

    /// The frontmost app's pid: where drive-mode key events land.
    public var frontmostPID: () -> pid_t? = { Apps.frontmost?.processIdentifier }
    /// Drive in Private mode: keys go to the frontmost app, so they may be
    /// posted only while that is the target. Replaceable in tests.
    public lazy var targetIsFront: () -> Bool = { [unowned self] in
        guard let name = self.targetApp, let pid = Apps.find(name)?.processIdentifier else { return false }
        return self.frontmostPID() == pid
    }
    /// How long drive mode waits for the target to come forward after a click.
    public var frontmostWait: Double = 0.5
    /// How long `axType` polls `AXValue` after an AX write returns success, so
    /// asynchronous AX trees (Chromium/Electron `contenteditable`) settle before
    /// falling back to key events (which would otherwise insert a duplicate copy).
    public var axTypeSettleTimeout: Double = 0.2
    var axTypeSleep: (useconds_t) -> Void = { usleep($0) }

    public init(mode: InputMode, targetApp: String? = nil, poster: EventPoster? = nil, clock: SessionClock = SessionClock()) {
        self.mode = mode
        self.targetApp = targetApp
        // Dry-run and Guide never get a poster that can reach the OS.
        self.poster = poster ?? (mode == .dryRun || mode == .guide ? RecordingPoster() : CGEventPoster())
        self.clock = clock
    }

    public var inputBackend: String {
        switch mode {
        case .dryRun, .guide: return "none"
        case .background: return "ax+pid"
        case .drive: return "cgevent"
        }
    }

    /// Guide mode's refusal, for every command that is not guide-safe.
    public static let guideRefusal = "guide_mode: Guide never acts; point, circle or say instead"

    // MARK: - Target resolution

    public func targetPID(at point: CGPoint?) -> pid_t? {
        if let name = targetApp {
            return Apps.find(name)?.processIdentifier
        }
        if let p = point, let pid = Apps.pidAt(p, excluding: [ownPID]) { return pid }
        // Keys follow the last app clicked or opened, never the frontmost
        // app: in Background mode that is whatever the user is in (a chat, a
        // terminal), and typed text would land there.
        return lastPID
    }

    /// The pid of an app just opened from `path` (Background: keys go there next).
    public var pidOfOpenedApp: (String) -> pid_t? = { path in
        let isIt: (NSRunningApplication) -> Bool = { Executor.isRunning($0, .app(path: path)) }
        // Two copies can run: the one in front is the one that was opened.
        if let front = Apps.frontmost, isIt(front) { return front.processIdentifier }
        return NSWorkspace.shared.runningApplications.first(where: isIt)?.processIdentifier
    }

    // MARK: - Execute

    public func execute(_ cmd: Command, mapping: Mapping?) -> ExecOutcome {
        // Guide never acts: refused before planning, so nothing is posted or held.
        if mode == .guide && !cmd.isGuideSafe {
            return ExecOutcome(ok: false, error: Self.guideRefusal, via: "none")
        }
        if cmd.element != nil {  // only executeElement acts on table ids
            return ExecOutcome(ok: false, error: "bad_command: element commands need an element table", via: "none")
        }
        typedLast = nil
        if case .type = cmd {} else if !cmd.isShow { replaceOnType = nil }  // only the very next step replaces
        if case .open(let name) = cmd { return open(name) }
        if case .type(let text) = cmd, mode == .drive || mode == .background,
           let body = Self.beforeReturn(text), typesIntoOneLine() {
            let typed = body.isEmpty ? ExecOutcome(ok: true, via: "noop") : execute(.type(text: body), mapping: mapping)
            return typed.ok ? pressReturn(after: typed, mapping: mapping) : typed
        }
        var planHeld = held
        let planned: [OSEvent]
        do {
            planned = try EventPlanner.plan(cmd, mapping: mapping, held: &planHeld)
        } catch {
            return ExecOutcome(ok: false, error: "no_frame_mapping", via: "none")
        }
        let cursor: CGPoint? = cmd.point.flatMap { p in
            mapping.map { m in let g = m.toGlobal(Double(p.x), Double(p.y)); return CGPoint(x: g.x, y: g.y) }
        }
        if cmd.isShow {  // points and ink: the overlay draws them, in every mode
            return ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), cursor: cursor)
        }
        switch mode {
        case .guide:
            // Only guide-safe commands get here, and they plan no input
            // (a wait plans a sleep, which the session runs off this queue).
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), cursor: cursor)
        case .dryRun:
            held = planHeld
            for e in planned { try? poster.post(e, to: .system) }
            return ExecOutcome(ok: true, via: cmd.isMutating || cursor != nil ? "dry-run" : "noop", postedAt: clock.now(),
                               planned: planned, cursor: cursor)
        case .drive:
            // A release without a point (`release_mouse`) always goes through.
            if targetApp != nil, restrictClicksToTarget, planned.contains(where: { $0.kind == .mouseDown || $0.kind == .scroll || ($0.kind == .mouseUp && $0.x != nil) }) {
                // HID events land on the frontmost window under the point:
                // refuse any where that is not the target app's.
                guard let stack = windowStack() else {
                    return ExecOutcome(ok: false, error: "no_target_app", via: "none", planned: planned, cursor: cursor)
                }
                if let off = CaptureSource.offTarget(planned, stack: stack, pointer: pointerLocation()) {
                    let msg = Self.offTarget(app: targetApp ?? "the target app", blocker: off.blocker)
                    var out = ExecOutcome(ok: false, error: msg.error, via: "none", planned: planned, cursor: cursor)
                    out.localNote = msg.localNote
                    return out
                }
            }
            // Releases always go through; a new key or text must reach the target.
            if targetApp != nil, restrictClicksToTarget, planned.contains(where: { $0.kind == .keyDown || $0.kind == .unicode }), !waitTargetFront() {
                return ExecOutcome(ok: false, error: "off_target_window: \(targetApp ?? "the target app") is not in front, so keys would reach another app; "
                    + "open it or click in it first", via: "none", planned: planned, cursor: cursor)
            }
            let events = typedEvents(cmd, planned: planned, pid: frontmostPID())
            let t = clock.now()
            do {
                try postAll(events, to: .system)
            } catch {
                return ExecOutcome(ok: false, error: "\(error)", via: "hid-events", planned: events, cursor: cursor)
            }
            return ExecOutcome(ok: true, via: events.isEmpty ? "noop" : "hid-events", postedAt: t, planned: events, cursor: cursor)
        case .background:
            return background(cmd, planned: planned, planHeld: planHeld, cursor: cursor)
        }
    }

    func postAll(_ evs: [OSEvent], to target: PostTarget) throws {
        do {
            for e in evs {
                if stopped { throw PostError.stopped }
                try poster.post(e, to: target)
                if e.kind != .sleep { postedCount += 1 }
                // Track only events actually posted, including partial chords and drags.
                switch e.kind {
                case .keyDown:
                    if let key = e.key, !held.keys.contains(key) { held.keys.append(key) }
                case .keyUp: held.keys.removeAll { $0 == e.key }
                case .mouseDown: held.button = e.button
                case .mouseUp: held.button = nil
                default: break
                }
            }
        } catch PostError.stopped {
            throw PostError.stopped  // whoever stopped it releases what is held
        } catch {
            releaseAll()
            throw error
        }
    }

    func background(_ cmd: Command, planned: [OSEvent], planHeld: HeldState, cursor: CGPoint?) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none", planned: planned, cursor: cursor) }

        switch cmd {
        case .say, .done, .note, .taskAdd, .taskActivate, .taskDone:
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .wait(let ms):
            usleep(useconds_t(max(0, ms)) * 1000)
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .inspect:
            guard let p = cursor, let pid = targetPID(at: p) else { return fail("no_target_app") }
            let node = AXNode.application(pid: pid).element(at: p)
            return ExecOutcome(ok: true, via: "ax-read", postedAt: clock.now(), observed: node?.summary ?? [:], planned: planned, cursor: cursor)
        default:
            break
        }

        guard let pid = targetPID(at: cursor) else {
            return fail(openedNothing ? Self.openedNothingError : "no_target_app")
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        lastPID = pid
        openedNothing = false
        let app = AXNode.application(pid: pid)

        // Clicks, Tab, Return and Escape can move the focus: a field clicked
        // before them is no longer where typed text belongs.
        if Self.movesFocus(cmd) { lastFocused = nil }

        // AX first. AX actions carry no modifiers, so while keys are held
        // (cmd-click, shift-return) the events below do it.
        switch preferAX ? cmd : .wait(ms: 0) {
        case .click(_, _, let button, let count) where button == .left && count == 1 && held.isEmpty:
            if let p = cursor, let hit = app.elementOrDeepest(at: p) {
                if let out = axClick(hit, planned: planned, cursor: p) { return out }
            }
        case .type(let text):
            if let out = axType(text, app: app, planned: planned) { return out }
        case .press(let keys) where keys.count == 1 && held.isEmpty:
            if let out = axPress(keys[0], app: app, planned: planned) { return out }
        default:
            break
        }

        // Fallback: events to the process; the real pointer stays put.
        let events = typedEvents(cmd, planned: planned, pid: pid)
        let t = clock.now()
        do {
            try postAll(events, to: .process(pid))
        } catch {
            return fail("\(error)")
        }
        var observed: [String: String] = ["pid": String(pid)]
        if let f = app.focused { observed.merge(f.summary.mapValues { $0 }, uniquingKeysWith: { a, _ in a }) }
        return ExecOutcome(ok: true, via: events.isEmpty ? "noop" : "pid-events", postedAt: t, observed: observed, planned: events, cursor: cursor)
    }

    /// What to post for `cmd`: `planned`, or for text single key presses when
    /// no text field has the focus, as the app then reads the keys themselves
    /// (Calculator). Selects the old text first where the new text replaces it.
    func typedEvents(_ cmd: Command, planned: [OSEvent], pid: pid_t?) -> [OSEvent] {
        guard case .type(let text) = cmd, !text.isEmpty else { return planned }
        selectOldText()
        guard held.isEmpty, text.count <= Self.maxTypedKeys, let pid, !textFieldFocused(pid) else { return planned }
        return Self.keyEvents(text, stroke: strokeFor)
    }

    static let openedNothingError = "no_target_app: the app that open named was not found running, "
        + "so keys would reach another app; open it again or click in its window first"

    /// Longer text goes in as unicode chunks: key by key would take long, and
    /// in Drive another app could come to the front meanwhile.
    static let maxTypedKeys = 60
    /// Between two typed keys, so an app that handles one at a time keeps up.
    static let typedKeyPauseMs = 10

    /// The key that types a character on the user's layout. Replaceable in tests.
    var strokeFor: (String) -> KeyStroke? = { KeyboardLayout.shared.stroke(for: $0) }

    /// Text as single key presses, for apps that read key codes: posted as
    /// one unicode event, "12 * 34 =" left only the 1 in Calculator. Each
    /// press carries its character too. Characters without a key, and line
    /// breaks and tabs, stay unicode events.
    static func keyEvents(_ text: String, stroke: (String) -> KeyStroke?) -> [OSEvent] {
        var evs: [OSEvent] = []
        for ch in text {
            let s = String(ch), key = s.lowercased()
            if !evs.isEmpty { evs.append(OSEvent(.sleep, ms: typedKeyPauseMs)) }
            if key.count == 1, !ch.isNewline, ch != "\t", stroke(key) != nil {
                let flags = s == key ? 0 : Keys.flags(for: ["shift"])
                evs.append(OSEvent(.keyDown, key: key, flags: flags, text: s))
                evs.append(OSEvent(.keyUp, key: key, flags: flags, text: s))
            } else {
                evs.append(OSEvent(.unicode, text: s))
            }
        }
        return evs
    }

    /// The next `type` replaces what `node` holds, when it is a one-line field.
    /// A password field is left alone: what it holds cannot be read back.
    func replaceNext(in node: AXNode) {
        replaceOnType = AXNode.singleLineRoles.contains(node.role) && !node.isSecure ? node : nil
    }

    /// Before typed keys: Cmd+A in the field whose text they replace. Only
    /// while that field has the focus, or it would select something else.
    func selectOldText() {
        guard let n = replaceOnType else { return }
        replaceOnType = nil
        guard held.isEmpty, n.value != "", let f = focusedNode(n.pid), CFEqual(f.element, n.element) else { return }
        _ = execute(.press(keys: ["cmd", "a"]), mapping: nil)
    }

    /// `text` without the line breaks at its end, or nil when it has none.
    static func beforeReturn(_ text: String) -> String? {
        guard let last = text.last, last.isNewline else { return nil }
        return String(text[..<(text.lastIndex { !$0.isNewline }.map(text.index(after:)) ?? text.startIndex)])
    }

    /// Whether text typed now lands in a one-line field (an address or search
    /// bar). There a line break at the end means Return: put in as text it is
    /// dropped and the page never opens. Replaceable in tests.
    lazy var typesIntoOneLine: () -> Bool = { [unowned self] in
        guard let pid = self.mode == .drive ? self.frontmostPID() : self.targetPID(at: nil) else { return false }
        let focused = AXNode.application(pid: pid).focused
        // Drive's keys follow the real focus; Background's text may go to the field clicked last (axType).
        let nodes = self.mode == .drive ? [focused] : [focused, self.lastFocused]
        return nodes.compactMap { $0 }.first { $0.isText && $0.pid == pid }.map { AXNode.singleLineRoles.contains($0.role) } ?? false
    }

    /// A real Return key after text that went in. The outcome keeps how and
    /// what was typed; a Return that could not be sent is an error.
    func pressReturn(after typed: ExecOutcome, mapping: Mapping?) -> ExecOutcome {
        let key = run(eventsOnly: true) { execute(.press(keys: ["return"]), mapping: mapping) }
        var out = typed
        out.ok = key.ok
        out.error = key.error
        out.postedAt = key.postedAt ?? typed.postedAt
        out.planned = typed.planned + key.planned
        out.observed["return"] = key.ok ? "pressed" : "not pressed; the text is already in the field"
        return out
    }

    static func movesFocus(_ cmd: Command) -> Bool {
        switch cmd {
        case .click, .double, .drag: return true
        case .press(let keys): return keys.last.map { ["tab", "return", "escape"].contains($0) } ?? false
        default: return false
        }
    }

    /// Press a button-like element, or focus a text element.
    func axClick(_ hit: AXNode, planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        var node: AXNode? = hit
        for _ in 0..<4 {
            guard let n = node else { break }
            if n.isText {
                let t = clock.now()
                guard n.set(kAXFocusedAttribute, kCFBooleanTrue) else { return nil }
                lastFocused = n
                replaceNext(in: n)
                if n.role == "AXTextArea" { n.placeCaret(at: cursor) }  // text goes where the click was
                var obs = n.summary
                obs["focused"] = String(AXNode.application(pid: n.pid).focused.map { CFEqual($0.element, n.element) } ?? false)
                return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: obs, planned: planned, cursor: cursor)
            }
            if AXNode.pressRoles.contains(n.role), n.actions.contains(kAXPressAction) {
                let t = clock.now()
                guard n.perform(kAXPressAction) else { return nil }
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: n.summary, planned: planned, cursor: cursor)
            }
            node = n.parent
        }
        return nil
    }

    /// Testable seam for `axType`: wraps the AX attributes of one focused text field.
    struct AXTextField {
        var isSecure: Bool
        var readValue: () -> String?
        var isSettable: (String) -> Bool
        var set: (String, String) -> Bool
        /// Select everything the field holds; false when that did not work.
        var selectAll: () -> Bool
        var summary: () -> [String: String]

        init(_ node: AXNode) {
            isSecure = node.isSecure
            readValue = { node.value }
            isSettable = { node.isSettable($0) }
            set = { node.set($0, $1 as CFString) }
            selectAll = { node.selectAllText() }
            summary = { node.summary }
        }

        init(isSecure: Bool = false, readValue: @escaping () -> String?, isSettable: @escaping (String) -> Bool,
             set: @escaping (String, String) -> Bool, selectAll: @escaping () -> Bool = { false }, summary: @escaping () -> [String: String] = { ["role": "AXTextArea"] })
        {
            self.isSecure = isSecure
            self.readValue = readValue
            self.isSettable = isSettable
            self.set = set
            self.selectAll = selectAll
            self.summary = summary
        }
    }

    static func normalizeAXText(_ s: String) -> String {
        s.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .replacingOccurrences(of: "\u{00A0}", with: " ")
    }

    static func occurrenceCount(of needle: String, in haystack: String) -> Int {
        guard !needle.isEmpty else { return 0 }
        var count = 0
        var start = haystack.startIndex
        while let range = haystack.range(of: needle, range: start..<haystack.endIndex) {
            count += 1
            start = range.upperBound
        }
        return count
    }

    /// True when `after` reflects inserting `text` into `before`, allowing
    /// editor normalization (e.g. Electron/Chromium `contenteditable` reporting
    /// `"\n"` when empty and `text + "\n"` after insert, or NBSP spaces).
    static func didAXInsert(_ text: String, before: String, after: String, requireCountIncrease: Bool) -> Bool {
        let normText = normalizeAXText(text)
        guard !normText.isEmpty else { return false }
        let normBefore = normalizeAXText(before)
        let normAfter = normalizeAXText(after)
        guard normAfter != normBefore, normAfter.contains(normText) else { return false }
        if requireCountIncrease && normBefore.contains(normText) {
            return occurrenceCount(of: normText, in: normAfter) > occurrenceCount(of: normText, in: normBefore)
        }
        return true
    }

    func waitForAXInsert(_ text: String, before: String, field: AXTextField, requireCountIncrease: Bool) -> String? {
        let stepUs: useconds_t = 10_000  // 10 ms
        let maxPolls = max(0, Int((axTypeSettleTimeout * 1000 / 10).rounded()))
        for attempt in 0...maxPolls {
            let after = field.readValue() ?? ""
            if Self.didAXInsert(text, before: before, after: after, requireCountIncrease: requireCountIncrease) {
                return after
            }
            if attempt < maxPolls { axTypeSleep(stepUs) }
        }
        return nil
    }

    /// The field took the text but reads back something else (a web search
    /// box that reformats it, or reports it late): count it as typed. Trying
    /// the next way as well typed it twice on the Mac ("weather in
    /// Lisbonweather in Lisbon"); the model sees the screen and can fix it.
    func changedAnyway(before: String, field: AXTextField, via: String, at t: Double, planned: [OSEvent]) -> ExecOutcome? {
        let now = field.readValue() ?? ""
        guard Self.normalizeAXText(now) != Self.normalizeAXText(before) else { return nil }
        var obs = field.summary()
        obs["value"] = now
        return ExecOutcome(ok: true, via: via, postedAt: t, observed: obs, planned: planned)
    }

    /// Insert text into the focused text element of the app.
    func axType(_ text: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        let candidates = [app.focused, lastFocused].compactMap { $0 }.filter { $0.isText && $0.pid == app.pid }
        guard let node = candidates.first else { return nil }
        return axType(text, into: node, planned: planned)
    }

    func axType(_ text: String, into node: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        let replace = replaceOnType.map { CFEqual($0.element, node.element) } ?? false
        let out = axType(text, field: AXTextField(node), planned: planned, replace: replace)
        if out != nil { replaceOnType = nil }  // else the typed keys replace it
        return out
    }

    func axType(_ text: String, field: AXTextField, planned: [OSEvent], replace: Bool = false) -> ExecOutcome? {
        guard !text.isEmpty else { return nil }
        let before = field.readValue() ?? ""
        let t = clock.now()
        // 0) Right after Freefall's own click into a one-line field: replace it.
        let replacing = replace && !field.isSecure && !before.isEmpty
        if replacing {
            if Self.normalizeAXText(before) == Self.normalizeAXText(text) {
                return ExecOutcome(ok: true, via: "ax-replace", postedAt: t, observed: field.summary(), planned: planned)
            }
            if field.isSettable(kAXValueAttribute), field.set(kAXValueAttribute, text) {
                if let after = waitForAXInsert(text, before: before, field: field, requireCountIncrease: false) {
                    var obs = field.summary()
                    obs["value"] = after
                    return ExecOutcome(ok: true, via: "ax-replace", postedAt: t, observed: obs, planned: planned)
                }
                if let out = changedAnyway(before: before, field: field, via: "ax-replace", at: t, planned: planned) { return out }
            }
            guard field.selectAll() else { return nil }  // then 1) replaces it
        }
        // 1) Replace the selection (inserts at the caret, like typing).
        if field.isSettable(kAXSelectedTextAttribute), field.set(kAXSelectedTextAttribute, text) {
            if field.isSecure {
                return ExecOutcome(ok: true, via: "ax-insert", postedAt: t, observed: field.summary(), planned: planned)
            }
            if let after = waitForAXInsert(text, before: before, field: field, requireCountIncrease: false) {
                var obs = field.summary()
                obs["value"] = after
                return ExecOutcome(ok: true, via: "ax-insert", postedAt: t, observed: obs, planned: planned)
            }
            if let out = changedAnyway(before: before, field: field, via: "ax-insert", at: t, planned: planned) { return out }
        }
        if replacing { return nil }  // never add to the old text
        // 2) Set the whole value. Empty Chromium/Electron `contenteditable`
        // fields report `"\n"` as their empty-block sentinel; drop it so we do
        // not prepend a stray leading newline/space before the dictated text.
        let nextValue = (before == "\n" || before == "\r\n") && !text.hasPrefix("\n") ? text : before + text
        if field.isSettable(kAXValueAttribute), field.set(kAXValueAttribute, nextValue) {
            if field.isSecure {
                return ExecOutcome(ok: true, via: "ax-value", postedAt: clock.now(), observed: field.summary(), planned: planned)
            }
            if let after = waitForAXInsert(text, before: before, field: field, requireCountIncrease: true) {
                var obs = field.summary()
                obs["value"] = after
                return ExecOutcome(ok: true, via: "ax-value", postedAt: clock.now(), observed: obs, planned: planned)
            }
            if let out = changedAnyway(before: before, field: field, via: "ax-value", at: clock.now(), planned: planned) { return out }
        }
        return nil
    }

    /// Return confirms and Escape cancels the focused element when it supports it.
    func axPress(_ key: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        guard let f = app.focused else { return nil }
        let action: String
        switch key {
        case "return": action = kAXConfirmAction
        case "escape": action = kAXCancelAction
        default: return nil
        }
        guard f.actions.contains(action) else { return nil }
        // Finder's Go to Folder box takes the action and does nothing (Mac
        // recording, Dec 22): a real Return key goes there.
        if key == "return", NSRunningApplication(processIdentifier: app.pid)?.bundleIdentifier == "com.apple.finder" { return nil }
        let t = clock.now()
        guard f.perform(action) else { return nil }
        return ExecOutcome(ok: true, via: "ax-confirm", postedAt: t, observed: f.summary, planned: planned)
    }

    // MARK: - open "name"

    /// Name -> app or folder on this Mac (OpenTarget), else a running app by
    /// name or bundle id. Replaceable in tests.
    public var resolveOpen: (String) -> OpenTarget? = { name in
        let fm = FileManager.default
        let isFolder: (String) -> Bool = { p in
            var dir: ObjCBool = false
            return fm.fileExists(atPath: p, isDirectory: &dir) && dir.boolValue && !NSWorkspace.shared.isFilePackage(atPath: p)
        }
        if let t = OpenTarget.resolve(name, home: fm.homeDirectoryForCurrentUser.path, isFolder: isFolder,
                                      list: { (try? fm.contentsOfDirectory(atPath: $0)) ?? [] }) {
            return t
        }
        if !name.hasPrefix("/"), !name.hasPrefix("~"), let url = Apps.find(name)?.bundleURL { return .app(path: url.path) }
        return nil
    }

    /// Opens the app (NSWorkspace) or the folder (in Finder). `activate`:
    /// bring it forward (see `bringsForward`).
    /// Returns an error string or nil. Replaceable in tests.
    public var performOpen: (OpenTarget, Bool) -> String? = { target, activate in
        let ws = NSWorkspace.shared
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = activate
        let done = DispatchSemaphore(value: 0)
        var failed = false
        switch target {
        case .app(let path):
            ws.openApplication(at: URL(fileURLWithPath: path), configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        case .folder(let path):
            // Finder, never the folder's default handler: a folder only ever shows in Finder.
            guard let finder = ws.urlForApplication(withBundleIdentifier: "com.apple.finder") else { return "open_failed" }
            ws.open([URL(fileURLWithPath: path, isDirectory: true)], withApplicationAt: finder, configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        }
        if done.wait(timeout: .now() + 5) == .timedOut { return "open_timeout" }
        if failed { return "open_failed" }
        // macOS may open an app and still refuse to bring it forward
        // ("Denying Calculator the right to be in front"). Accessibility may
        // do it all the same.
        if activate, !Executor.frontIs(target), let pid = NSWorkspace.shared.runningApplications
            .first(where: { Executor.isRunning($0, target) })?.processIdentifier {
            _ = AXNode.application(pid: pid).set(kAXFrontmostAttribute, kCFBooleanTrue)
        }
        return nil
    }

    /// Whether a running app is the one `open` meant. By bundle id too:
    /// Safari runs from another path than the one it is opened by.
    static func isRunning(_ app: NSRunningApplication, _ target: OpenTarget) -> Bool {
        switch target {
        case .folder: return app.bundleIdentifier == "com.apple.finder"
        case .app(let path):
            let url = URL(fileURLWithPath: path)
            return isSameApp(path: app.bundleURL?.path, id: app.bundleIdentifier, asPath: path) { Bundle(url: url)?.bundleIdentifier }
        }
    }

    static func isSameApp(path running: String?, id: String?, asPath path: String, wantedID: () -> String?) -> Bool {
        func real(_ p: String) -> String { URL(fileURLWithPath: p).resolvingSymlinksInPath().standardizedFileURL.path }
        if let running, real(running) == real(path) { return true }
        guard let id else { return false }
        return wantedID()?.lowercased() == id.lowercased()
    }

    static func frontIs(_ target: OpenTarget) -> Bool { Apps.frontmost.map { isRunning($0, target) } ?? false }

    /// Whether what `open` opened is the front app. Replaceable in tests.
    public var isInFront: (OpenTarget) -> Bool = { Executor.frontIs($0) }
    /// How long an opened app gets to come to the front, each of two tries.
    public var openFrontWait: Double = 1

    func waitInFront(_ target: OpenTarget) -> Bool {
        let deadline = Date().addingTimeInterval(openFrontWait)
        while true {
            if isInFront(target) { return true }
            if Date() >= deadline || stopped { return false }
            usleep(20_000)
        }
    }

    /// With a target app, `open` may only bring that app forward.
    func isTargetApp(_ path: String) -> Bool {
        guard let t = targetApp?.lowercased() else { return true }
        let url = URL(fileURLWithPath: path).standardizedFileURL
        if let running = Apps.find(t), Self.isRunning(running, .app(path: path)) { return true }
        if url.deletingPathExtension().lastPathComponent.lowercased() == t { return true }
        return Bundle(url: url)?.bundleIdentifier?.lowercased() == t
    }

    /// Whether `open` brings the app forward. Drive does. Background does too
    /// when the frames are the whole screen (no target app): an app opened
    /// behind is not in any frame, so the model saw no Safari and opened it
    /// six times (Mac test). With a target app the frames follow its windows
    /// wherever they are, so it opens behind the user's work.
    var bringsForward: Bool { mode == .drive || (mode == .background && targetApp == nil) }

    /// `open "name"`: no input events. Dry-run resolves and reports only.
    /// Background brings it forward only without a target app (`bringsForward`);
    /// drive brings it forward. A session with a target app opens only that app. What the
    /// brain gets back is the kind (app or folder), never another app's name.
    func open(_ name: String) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        // Until the app is found, the next keys belong to no app, least of all the one before.
        if mode == .background, targetApp == nil {
            releaseAll()
            lastPID = nil
            lastFocused = nil
            openedNothing = true
        }
        // execute() refuses this first in Guide; kept here too so no path opens an app.
        if mode == .guide { return fail(Self.guideRefusal) }
        guard let target = resolveOpen(name) else { return fail("open_not_found") }
        let kind: String
        switch target {
        case .app(let path):
            kind = "app"
            if !isTargetApp(path) { return fail("off_target_app") }
        case .folder:
            kind = "folder"
            if targetApp != nil { return fail("off_target_app") }
        }
        if mode == .dryRun {
            return ExecOutcome(ok: true, via: "dry-run", postedAt: clock.now(), observed: ["open": kind])
        }
        let t = clock.now()
        if let err = performOpen(target, bringsForward) { return fail(err) }
        var observed = ["open": kind]
        if bringsForward {
            // "Opened" is not "in front": the next step would act on another app.
            var front = waitInFront(target)
            if !front, !stopped, performOpen(target, true) == nil { front = waitInFront(target) }
            if stopped { return fail("\(PostError.stopped)") }
            observed["front"] = front ? "yes" : "no"
        }
        if mode == .background {
            // The app opened behind the user's: the next keys belong to it.
            func find() -> pid_t? {
                switch target {
                case .app(let path): return pidOfOpenedApp(path)
                case .folder: return Apps.find("com.apple.finder")?.processIdentifier
                }
            }
            var pid = find()
            let deadline = Date().addingTimeInterval(openFrontWait)
            while pid == nil, Date() < deadline, !stopped {  // still starting
                usleep(20_000)
                pid = find()
            }
            if let pid, pid != ownPID {
                if !held.isEmpty && lastPID != pid { releaseAll() }
                lastPID = pid
                openedNothing = false
            } else {
                observed["running"] = "no"  // openedNothing: the next keys are refused
            }
        }
        return ExecOutcome(ok: true, via: "workspace", postedAt: t, observed: observed)
    }

    // MARK: element commands (press #N, type #N "...", focus #N)

    /// Act on an element of an `ax.elements` table. Refuses an element that
    /// is not in the target app, or on the whole screen not in the app in
    /// front (`off_target_element`), and one whose role,
    /// name or frame changed since the table was sent (`stale_target`).
    /// Dry-run only re-reads it. Otherwise the AX action comes first; when the
    /// element has none, the command falls back to a click or typed keys at
    /// the element (the same path, and checks, as pixel commands).
    /// `frame` is the frame the line was written for: it tells one turn from the next.
    public func executeElement(_ cmd: Command, node: AXNode, expected: ElementSnapshot, mapping: Mapping?, frame: UInt32? = nil) -> ExecOutcome {
        func fail(_ why: String, _ detail: String? = nil) -> ExecOutcome {
            ExecOutcome(ok: false, error: why, via: "none", observed: detail.map { ["detail": $0] } ?? [:])
        }
        if mode == .guide && !cmd.isGuideSafe { return fail(Self.guideRefusal) }
        let found = targetApp == nil ? frontmostPID() : targetApp.flatMap { Apps.find($0)?.processIdentifier }
        guard let pid = found else { return fail("no_target_app") }
        guard (expected.owner ?? expected.pid) == pid, node.pid == expected.pid else {
            return fail("off_target_element", targetApp == nil ? "another app is in front now" : nil)
        }
        let now = ElementReader.snapshot(node)
        if let why = ElementCheck.changed(expected, now) { return fail("stale_target", why) }
        guard let now else { return fail("stale_target", "element gone") }
        let center = now.center.map { CGPoint(x: $0.x, y: $0.y) }
        if case .pointElement = cmd {
            // Re-read and checked like any element line; then only shown.
            var out = ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), observed: node.summary, cursor: center)
            if now.frame.count == 4 { out.area = CGRect(x: now.frame[0], y: now.frame[1], width: now.frame[2], height: now.frame[3]) }
            return out
        }
        if case .focusElement = cmd {} else if !now.enabled { return fail("element_disabled") }
        if mode == .dryRun {
            return ExecOutcome(ok: true, via: "dry-run", postedAt: clock.now(), observed: node.summary, cursor: center)
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        lastPID = pid
        let app = AXNode.application(pid: pid)
        let t = clock.now()
        // A second `type #N` for this field in the same turn: long text in parts.
        var goesOn = false
        if case .typeElement = cmd, let last = typedLast { goesOn = last.frame == frame && CFEqual(last.node.element, node.element) }
        typedLast = nil
        replaceOnType = nil

        func focus() -> Bool {
            if goesOn, let f = focusedNode(pid), CFEqual(f.element, node.element) { return true }  // focusing again could select the text
            guard node.set(kAXFocusedAttribute, kCFBooleanTrue) else { return false }
            lastFocused = node
            if !goesOn { replaceNext(in: node) }
            return true
        }
        func click() -> ExecOutcome {
            let out = atCenter(.click(x: 0, y: 0, button: .left, count: 1))
            if out.ok { if goesOn { replaceOnType = nil } else { replaceNext(in: node) } }
            return out
        }
        // The pixel path at the element's centre, for elements without the AX action.
        func atCenter(_ c: Command) -> ExecOutcome {
            guard let p = center, let m = mapping, let shot = m.toShot(Double(p.x), Double(p.y)) else {
                return fail("no_frame_mapping")
            }
            switch c {
            case .click: return execute(.click(x: shot.x, y: shot.y, button: .left, count: 1), mapping: m)
            default: return execute(c, mapping: m)
            }
        }

        switch cmd {
        case .pressElement:
            if !node.isText { lastFocused = nil }
            if node.isText {
                if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            } else if preferAX, node.actions.contains(kAXPressAction), node.perform(kAXPressAction) {
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: node.summary, cursor: center)
            }
            return click()
        case .focusElement:
            if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            // A click focuses a text field, but it presses anything else, and
            // the brain lets focus through without a safety check.
            guard node.isText else { return fail("bad_command: that element cannot take focus") }
            return click()
        case .typeElement(_, let text):
            let body = AXNode.singleLineRoles.contains(node.role) ? Self.beforeReturn(text) : nil
            let typed = body ?? text
            var out = typeIntoElement(typed, pid: pid, mapping: mapping, focus: focus,
                                      // The named field itself: the app may still report another one as focused.
                                      axInsert: {
                                          if typed.isEmpty { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t) }
                                          return node.isText ? self.axType(typed, into: node, planned: []) : self.axType(typed, app: app, planned: [])
                                      },
                                      clickCenter: click)
            replaceOnType = nil
            if out.ok, !typed.isEmpty, body == nil { typedLast = (node, frame) }
            if out.ok, body != nil { out = returnInElement(after: out, pid: pid, mapping: mapping, clickCenter: click) }
            if out.ok { out.cursor = center }
            return out
        default:
            return fail("bad_command: not an element command")
        }
    }

    /// `type #N`: focus the field (or click it), insert the text through AX,
    /// else fall back to key events. In drive mode key events go to the
    /// system, that is to the frontmost app, and AX focus does not bring the
    /// target forward, so the fallback runs only while the target is
    /// frontmost: if it is not, the element's centre is clicked (the pixel
    /// path, with its window checks) and the target must then be frontmost,
    /// otherwise nothing is typed (`off_target_element`). Background mode
    /// posts keys to the target's pid, so it needs no such check.
    func typeIntoElement(_ text: String, pid: pid_t, mapping: Mapping?, focus: () -> Bool,
                         axInsert: () -> ExecOutcome?, clickCenter: () -> ExecOutcome) -> ExecOutcome {
        var clicked = false
        if !focus() {
            let c = clickCenter()
            guard c.ok else { return c }
            clicked = true
        }
        if let out = axInsert() { return out }
        if mode == .drive && frontmostPID() != pid {
            if !clicked {
                let c = clickCenter()
                guard c.ok else { return c }
            }
            guard waitFrontmost(pid) else {
                return ExecOutcome(ok: false, error: "off_target_element", via: "none",
                                   observed: ["detail": "target app is not frontmost; keys would reach another app"])
            }
        }
        let prevPreferAX = preferAX
        preferAX = false
        defer { preferAX = prevPreferAX }
        return execute(.type(text: text), mapping: mapping)  // keys to the focused field
    }

    /// Return after `type #N`. Text goes in through AX while another app is in
    /// front, but in drive mode the key goes to the frontmost app: bring the
    /// target forward first, or press nothing.
    func returnInElement(after typed: ExecOutcome, pid: pid_t, mapping: Mapping?, clickCenter: () -> ExecOutcome) -> ExecOutcome {
        if mode == .drive && frontmostPID() != pid {
            var out = typed
            out.ok = false
            out.observed["return"] = "not pressed; the text is already in the field"
            let c = clickCenter()
            guard c.ok else { out.error = c.error; out.localNote = c.localNote; return out }
            guard waitFrontmost(pid) else { out.error = "off_target_element"; return out }
        }
        return pressReturn(after: typed, mapping: mapping)
    }

    /// Run `body` with the AX path off when `eventsOnly` (a background retry
    /// after an AX press changed nothing): clicks and keys then go to the
    /// target's process as events. Call on the executor's queue.
    public func run<T>(eventsOnly: Bool, _ body: () -> T) -> T {
        guard eventsOnly else { return body() }
        let prev = preferAX
        preferAX = false
        defer { preferAX = prev }
        return body()
    }

    /// Run a queued command unless a stop came after `since` (`stops` when it
    /// was queued). Call on the executor's queue.
    public func run<T>(since: Int, _ body: () -> T) -> T? {
        guard since == stops else { return nil }
        runningSince = since
        defer { runningSince = nil }
        return body()
    }

    /// Any thread: the running command ends before its next event, and queued
    /// ones do not start. What it holds down is released by `releaseAll`.
    public func stopRunning() {
        lock.lock()
        _stops += 1
        lock.unlock()
    }

    /// The target comes forward a moment after a click in it or an `open`.
    func waitTargetFront() -> Bool {
        let deadline = Date().addingTimeInterval(frontmostWait)
        while true {
            if targetIsFront() { return true }
            if Date() >= deadline { return false }
            usleep(20_000)
        }
    }

    func waitFrontmost(_ pid: pid_t) -> Bool {
        let deadline = Date().addingTimeInterval(frontmostWait)
        while true {
            if frontmostPID() == pid { return true }
            if Date() >= deadline { return false }
            usleep(20_000)
        }
    }

    // MARK: - Stop

    /// Release every held key and button. Returns the names released
    /// (for `computer.input.nack.released`).
    @discardableResult
    public func releaseAll() -> [String] {
        let names = held.names
        guard !names.isEmpty else { return [] }
        let evs = EventPlanner.releaseAll(&held)
        switch mode {
        case .dryRun, .guide: break
        case .drive: for e in evs { try? poster.post(e, to: .system) }
        case .background:
            if let pid = lastPID { for e in evs { try? poster.post(e, to: .process(pid)) } }
        }
        return names
    }
}
