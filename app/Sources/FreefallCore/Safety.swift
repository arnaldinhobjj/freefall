import Foundation

/// Monotonic session clock in seconds; starts at 0 on `session.create`.
public final class SessionClock: @unchecked Sendable {
    private let start: UInt64
    public init() { start = DispatchTime.now().uptimeNanoseconds }
    public init(startNanos: UInt64) { start = startNanos }
    public func now() -> Double { Double(DispatchTime.now().uptimeNanoseconds &- start) / 1e9 }
    public func ms(since t: Double) -> Double { (now() - t) * 1000 }
}

/// Esc twice within `window` seconds stops everything. Pure logic.
public struct KillSwitch: Sendable {
    public var window: Double
    public private(set) var lastEscape: Double?
    public private(set) var reason: String?
    public var stopped: Bool { reason != nil }

    public init(window: Double = 1.0) { self.window = window }

    /// Feed an Esc key-down at time `t` (seconds). True if this one triggers the stop.
    public mutating func onEscape(at t: Double) -> Bool {
        if let last = lastEscape, t - last >= 0, t - last <= window {
            trigger("Esc pressed twice")
            lastEscape = nil
            return true
        }
        lastEscape = t
        return false
    }

    public mutating func trigger(_ why: String) { if reason == nil { reason = why } }
    public mutating func reset() {
        reason = nil
        lastEscape = nil
    }
}

/// What the listen-only tap saw, reduced to what the arbiter needs.
public struct ObservedInput: Equatable, Sendable {
    public enum Kind: String, Sendable { case keyDown, keyUp, flagsChanged, mouseDown, mouseUp, mouseMove, mouseDrag, scroll }
    public var kind: Kind
    public var keyCode: UInt16?
    /// kCGEventSourceUserData of the event; Freefall tags its own events.
    public var userData: Int64
    public var time: Double
    /// Pointer location (Quartz global points) for mouse events, when known.
    public var x: Double?
    public var y: Double?
    /// Scroll events: the distance, points.
    public var dx: Double
    public var dy: Double

    public init(kind: Kind, keyCode: UInt16? = nil, userData: Int64 = 0, time: Double, x: Double? = nil, y: Double? = nil,
                dx: Double = 0, dy: Double = 0) {
        self.kind = kind
        self.keyCode = keyCode
        self.userData = userData
        self.time = time
        self.x = x
        self.y = y
        self.dx = dx
        self.dy = dy
    }

    public var isOurs: Bool { userData == Freefall.eventTag }
}

/// Decides what user input means for a running agent (user priority rules).
///
/// - Agent-tagged events are ignored.
/// - Esc twice within 1 s: `.killAll` (NACK scope "escape").
/// - Any other user key or mouse button/scroll while commands are in flight:
///   `.interrupt` (NACK scope "user-input").
/// - Plain mouse motion interrupts only past `moveThreshold` events inside
///   `moveWindow` seconds, so a bumped trackpad does not stop a task, and,
///   when `minTravel` is above 0, only once that motion covers `minTravel`
///   points in a straight line (the pointer tolerance, `PointerTolerance`).
public struct InputArbiter: Sendable {
    public enum Decision: Equatable, Sendable { case ignore, interrupt, killAll }

    public var killSwitch = KillSwitch()
    public var moveThreshold = 3
    public var moveWindow = 0.25
    /// Straight-line travel (points) from the oldest motion event inside the
    /// window to the newest one before motion counts; 0 = any distance.
    /// Without locations on the events the count alone decides.
    public var minTravel = 0.0
    private var moves: [(time: Double, x: Double?, y: Double?)] = []
    public private(set) var lastUserInput: Double?

    public init() {}

    public init(tolerance: PointerTolerance) {
        apply(tolerance)
    }

    /// Use the motion rule of `t`. `.standard` is the rule above with its
    /// defaults (3 events in 0.25 s, any distance).
    public mutating func apply(_ t: PointerTolerance) {
        moveThreshold = t.moveThreshold
        moveWindow = t.moveWindow
        minTravel = t.minTravel
        moves.removeAll()
    }

    public mutating func observe(_ e: ObservedInput, agentBusy: Bool) -> Decision {
        if e.isOurs { return .ignore }
        if e.kind == .keyDown, e.keyCode == Keys.escapeKeyCode {
            lastUserInput = e.time
            if killSwitch.onEscape(at: e.time) { return .killAll }
            return agentBusy ? .interrupt : .ignore
        }
        lastUserInput = e.time
        guard agentBusy else { return .ignore }
        switch e.kind {
        case .keyDown, .mouseDown, .scroll, .mouseDrag, .flagsChanged:
            return .interrupt
        case .mouseMove:
            moves = moves.filter { e.time - $0.time <= moveWindow } + [(e.time, e.x, e.y)]
            guard moves.count >= moveThreshold else { return .ignore }
            guard minTravel > 0, let a = moves.first, let ax = a.x, let ay = a.y, let bx = e.x, let by = e.y else {
                return .interrupt
            }
            return hypot(bx - ax, by - ay) >= minTravel ? .interrupt : .ignore
        case .keyUp, .mouseUp:
            return .ignore
        }
    }

    public func idleFor(now: Double) -> Double { lastUserInput.map { now - $0 } ?? .infinity }
}

/// How much pointer motion counts as "you took control" (Settings > Safety).
/// Gamepad and assistive pointers (head pointers, joysticks, eye trackers)
/// drift and jitter by themselves, which Standard can read as a takeover.
///
/// - `standard` (default): 3 motion events within 0.25 s, any distance:
///   exactly the rule before this setting existed.
/// - `sensitive`: 2 motion events within 0.25 s.
/// - `assistive`: 3 motion events within 0.5 s that also travel at least
///   48 points in a straight line, so drift and jitter in place never stop a
///   task while a deliberate move (about 100 points a second or faster) does.
///
/// Only motion changes: a click, key, scroll or drag by the user interrupts
/// in every tolerance, and Esc twice always stops everything. Drive and
/// Dry-run use the chosen tolerance; Background keeps Standard
/// (`effective(for:)`).
public enum PointerTolerance: String, CaseIterable, Codable, Sendable {
    case sensitive, standard, assistive

    public var moveThreshold: Int { self == .sensitive ? 2 : 3 }
    public var moveWindow: Double { self == .assistive ? 0.5 : 0.25 }
    public var minTravel: Double { self == .assistive ? 48 : 0 }

    public var title: String {
        switch self {
        case .sensitive: return "Sensitive"
        case .standard: return "Standard"
        case .assistive: return "Assistive"
        }
    }

    public var note: String {
        switch self {
        case .sensitive: return "The smallest pointer move stops a task."
        case .standard: return "A short pointer move stops a task."
        case .assistive: return "For gamepad, head and other assistive pointers: drift is ignored, a deliberate move still stops a task."
        }
    }

    /// The tolerance takeover detection uses in `mode`: the chosen one in
    /// Drive and Dry-run, Standard in Background.
    public func effective(for mode: InputMode) -> PointerTolerance {
        mode == .background ? .standard : self
    }
}

/// Brightness samples of one frame (`FrameGate.grid`), to compare a small
/// part of two frames later on.
public struct LumaGrid: Equatable, Sendable {
    public var cells: [UInt8]
    public var cols: Int, rows: Int
    /// Size of the frame, pixels.
    public var width: Int, height: Int

    public init(cells: [UInt8], cols: Int, rows: Int, width: Int, height: Int) {
        self.cells = cells
        self.cols = cols
        self.rows = rows
        self.width = width
        self.height = height
    }

    /// What differs from `other` within `radius` pixels of a point: how many
    /// samples were looked at, how many changed by more than `threshold`, and
    /// the area of those, frame pixels. Nil when the frames cannot be compared.
    public func change(from other: LumaGrid, around p: (x: Int, y: Int), radius: Int,
                       threshold: Int = 12) -> (changed: Int, of: Int, rect: [Int])? {
        guard width == other.width, height == other.height, cols == other.cols, rows == other.rows, width > 0, height > 0,
              cells.count == cols * rows, other.cells.count == cells.count else { return nil }
        func col(_ x: Int) -> Int { min(cols - 1, max(0, x * cols / width)) }
        func row(_ y: Int) -> Int { min(rows - 1, max(0, y * rows / height)) }
        let cs = col(p.x - radius)...col(p.x + radius), rs = row(p.y - radius)...row(p.y + radius)
        var n = 0, minC = Int.max, minR = Int.max, maxC = -1, maxR = -1
        for r in rs {
            for c in cs where abs(Int(cells[r * cols + c]) - Int(other.cells[r * cols + c])) > threshold {
                n += 1
                minC = min(minC, c); maxC = max(maxC, c); minR = min(minR, r); maxR = max(maxR, r)
            }
        }
        let rect = n == 0 ? [] : [minC * width / cols, minR * height / rows,
                                  (maxC + 1 - minC) * width / cols, (maxR + 1 - minR) * height / rows]
        return (n, cs.count * rs.count, rect)
    }
}

/// Stale-target check (PROTOCOL.md "Ordering and freshness"): drop a command
/// whose frame is older than `staleMs` when the screen changed since. With
/// samples of both frames only the target counts: a slow model answers after
/// seconds, and something always moves somewhere on a screen by then.
public struct FrameHistory: Sendable {
    public struct Entry: Equatable, Sendable {
        public var seq: UInt32
        public var ts: Double
        public var changedRect: [Int]?
        public var grid: LumaGrid?
    }

    /// Why a command is stale, for the log.
    public struct Stale: Equatable, Sendable {
        public var seq: UInt32
        public var latest: UInt32
        public var age: Double
        /// The changed area, frame pixels; nil when it is not known.
        public var changed: [Int]?
    }

    /// How far around the target the pixels are compared, and the share of
    /// them that must differ: a blinking caret is no change, another button is.
    public static let targetRadius = 16, targetShare = 0.1

    public var staleMs: Double
    public var capacity: Int
    public private(set) var entries: [Entry] = []

    public init(staleMs: Double = 1500, capacity: Int = 128) {
        self.staleMs = staleMs
        self.capacity = capacity
    }

    public mutating func record(seq: UInt32, ts: Double, changedRect: [Int]?, grid: LumaGrid? = nil) {
        entries.append(Entry(seq: seq, ts: ts, changedRect: changedRect, grid: grid))
        if entries.count > capacity { entries.removeFirst(entries.count - capacity) }
    }

    public var latest: Entry? { entries.last }

    /// True when the command written against `seq` should be dropped. `point`
    /// is the command's target in frame pixels; when given, only changes that
    /// touch a small box around it count.
    public func isStale(seq: UInt32?, now: Double, point: (x: Int, y: Int)? = nil, radius: Int = 48) -> Bool {
        staleness(seq: seq, now: now, point: point, radius: radius) != nil
    }

    /// Nil while the command may still run. `radius` is for frames without
    /// samples, where only the area around everything that changed is known.
    public func staleness(seq: UInt32?, now: Double, point: (x: Int, y: Int)? = nil, radius: Int = 48) -> Stale? {
        guard let seq, let base = entries.first(where: { $0.seq == seq }) else { return nil }
        guard (now - base.ts) * 1000 > staleMs else { return nil }
        let later = entries.filter { $0.seq > seq }
        guard let last = later.last else { return nil }
        func stale(_ changed: [Int]?) -> Stale { Stale(seq: seq, latest: last.seq, age: now - base.ts, changed: changed) }
        guard let p = point else { return stale(nil) }
        if let then = base.grid, let new = last.grid {
            // Another frame size: the point is another place now.
            guard let d = new.change(from: then, around: p, radius: Self.targetRadius) else { return stale(nil) }
            return Double(d.changed) >= max(1, Double(d.of) * Self.targetShare) ? stale(d.rect) : nil
        }
        for e in later {
            guard let r = e.changedRect else { return stale(nil) }  // unknown region: assume it changed
            if r.isEmpty { continue }  // heartbeat: nothing changed since the previous frame
            guard r.count == 4 else { return stale(nil) }
            let hit = p.x + radius >= r[0] && p.x - radius <= r[0] + r[2] && p.y + radius >= r[1] && p.y - radius <= r[1] + r[3]
            if hit { return stale(r) }
        }
        return nil
    }
}
