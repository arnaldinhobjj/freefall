import AppKit
import Combine
import FreefallCore
import QuartzCore
import SwiftUI

/// State of the companion and everything around it (label pill, bubble,
/// confirmation pill, ink). Positions are Quartz global points. Advanced at
/// 60 Hz by `OverlayController`; views read `pose` and the published fields.
public final class BuddyModel: ObservableObject {
    public struct Pose: Equatable {
        public var tip: CGPoint = .zero
        public var tilt: Double = 0
        public var scale: Double = 1
        public var breath: Double = 0  // 0...1
        public var trail: [TrailDot] = []
        public var shake: CGFloat = 0
        public var time: Double = 0
    }

    public struct TrailDot: Equatable, Identifiable {
        public var id: Int
        public var point: CGPoint
        public var size: CGFloat
        public var alpha: Double
    }

    public struct Bubble: Equatable {
        public enum Style: Equatable { case transcript, say }
        public var text: String
        public var style: Style
        public var start: Double
        /// How long the type-on takes.
        var typeTime: Double { min(0.9, 0.022 * Double(text.count)) }
        /// Characters visible at `time` (type-on 22 ms per char, capped 0.9 s).
        public func visible(at time: Double) -> Int {
            guard style == .say, time < start + typeTime else { return text.count }
            let per = min(0.022, 0.9 / Double(max(1, text.count)))
            return min(text.count, max(0, Int((time - start) / per)))
        }
        /// It asks the user something: it waits for the answer
        /// (`BuddyModel.dismissQuestion`) instead of fading in seconds.
        public var isQuestion: Bool {
            let t = text.trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(.init(charactersIn: "\"'\u{201D}\u{2019})*")))
            return style == .say && (t.hasSuffix("?") || t.hasSuffix("\u{FF1F}"))
        }
        /// How long a question stays when nobody answers it (seconds).
        public static let questionSeconds = 120.0
        /// Time to read it, once it is typed.
        var readTime: Double {
            isQuestion ? Self.questionSeconds : 3 + 0.2 * Double(text.split(separator: " ").count)
        }
        public func expired(at time: Double) -> Bool {
            guard style == .say else { return false }
            return time > start + typeTime + readTime + Theme.Duration.slow
        }
        public func opacity(at time: Double) -> Double {
            guard style == .say else { return 1 }
            let fadeStart = start + typeTime + readTime
            return time < fadeStart ? 1 : max(0, 1 - (time - fadeStart) / Theme.Duration.slow)
        }
    }

    public struct Confirm: Equatable {
        public var id: String
        public var summary: String
        public var total: Double
        public var start: Double
        public var pausedFor: Double = 0
        public var hoverStart: Double?
        public func remaining(at time: Double) -> Double {
            let paused = pausedFor + (hoverStart.map { time - $0 } ?? 0)
            return max(0, total - (time - start - paused))
        }
    }

    /// A drawing on the overlay. Shapes: circle, rect (inspect), highlight,
    /// arrow (from `rect.origin` to `end`), label (a bubble next to `rect`),
    /// text, callout, path (a freehand stroke through `points`), panel (a
    /// titled card at one side of the display `rect` covers). Fades out over
    /// its last `fade` seconds.
    public struct Ink: Identifiable, Equatable {
        public var id = UUID()
        public var shape: String
        public var rect: CGRect  // global points
        public var color: Color
        public var until: Double
        public var text: String?
        /// Arrow head, global points.
        public var end: CGPoint?
        /// Draw only inside these rects (the target app's windows, global
        /// points); nil draws anywhere.
        public var clip: [CGRect]?
        public var fade: Double = 0.8
        /// Callouts: text size (small, medium, large) and the side of the
        /// anchor the box sits on (above, below, left, right).
        public var size: String? = nil
        public var side: String? = nil
        /// Stays until cleared, with an X while the pointer is over it.
        public var closable = false
        /// Marks drawn together (an outline and its label) close together.
        public var group: UUID? = nil
        /// Paths: the stroke, global points.
        public var points: [CGPoint] = []
        /// Panels: the heading above `text`.
        public var title: String? = nil

        /// The place it points at, global points; nil for a panel, which
        /// points at nothing.
        var place: CGPoint? {
            switch shape {
            case "panel": return nil
            case "callout": return rect.origin
            case "arrow": return end
            default: return CGPoint(x: rect.midX, y: rect.midY)
            }
        }

        public func opacity(at t: Double) -> Double {
            guard fade > 0 else { return t < until ? 1 : 0 }
            return max(0, min(1, (until - t) / fade))
        }
    }

    /// How long Guide ink and points stay up (seconds), fading at the end.
    public static let guideInkSeconds = 6.0
    /// How long marks stay when they wait to be cleared: a backstop for a
    /// forgotten one (the brain's CALLOUT_STAY_MS).
    public static let stayInkSeconds = 3600.0
    /// Marks with at least this long to live get an X.
    public static let closableAfter = 60.0

    /// The X shown beside the mark the pointer is over (global points).
    public struct InkClose: Equatable {
        public var id: UUID
        public var rect: CGRect
    }
    public static let closeSide: CGFloat = 20

    @Published public var state: BuddyState = .idle
    @Published public var labelText: String = ""
    @Published public private(set) var pose = Pose()
    @Published public var bubble: Bubble?
    @Published public var confirm: Confirm?
    @Published public var micLevel: Double = 0
    @Published public var ink: [Ink] = []
    @Published public var visible = true
    @Published public private(set) var burstStart: Double?
    @Published public private(set) var ripple: (point: CGPoint, time: Double)? {
        didSet {}
    }

    /// Off by default: Freefall's pointer is its own, like a second person's.
    /// It stays where it last worked instead of trailing the user's mouse.
    public var followPointer = false
    /// Every display (Quartz global points), main first; set by the overlay.
    var screens: [CGRect] = []
    /// Global frame of the visible pill (for click routing), set by the view.
    public var pillRect: CGRect?
    @Published public private(set) var inkClose: InkClose?
    /// Where text marks were drawn (global points), set by the view: their
    /// size depends on the text.
    var inkBox: [UUID: CGRect] = [:]
    public var onStop: (() -> Void)?
    public var onConfirm: ((String, Bool) -> Void)?

    var flight: Flight?
    var landing: [(Double, () -> Void)] = []
    var velocity = CGPoint.zero
    var lastAdvance: Double = 0
    var lastStateChange: Double = 0
    var errorStart: Double?
    var stateReset: Double?
    var rawLevel: Double = 0

    public init() {
        pose.tip = Self.home(Displays.main)
    }

    /// Where Freefall's own pointer waits before its first move: just under
    /// the cloud at the top centre of the main display, away from the user's.
    public static func home(_ d: DisplayGeometry) -> CGPoint {
        CGPoint(x: d.x + d.widthPt / 2, y: d.y + Theme.Buddy.homeDrop)
    }

    public static var now: Double { CACurrentMediaTime() }

    /// The one display that shows the pill: the one the tip is on, else the
    /// nearest (its display was unplugged, or the tip is just off an edge).
    static func pillScreen(tip: CGPoint, screens: [CGRect]) -> CGRect? {
        func distance(_ r: CGRect) -> CGFloat {
            hypot(max(r.minX - tip.x, 0, tip.x - r.maxX), max(r.minY - tip.y, 0, tip.y - r.maxY))
        }
        return screens.first { $0.contains(tip) } ?? screens.min { distance($0) < distance($1) }
    }

    /// Where the pill's centre goes on a screen of `size`: under the buddy
    /// (`body`, its centre), moved as little as needed to stay all on screen.
    static func pillCenter(body: CGPoint, pill: CGSize, screen size: CGSize) -> CGPoint {
        func clamp(_ v: CGFloat, _ half: CGFloat, _ length: CGFloat) -> CGFloat {
            max(half + 8, min(v, length - half - 8))
        }
        return CGPoint(x: clamp(body.x, pill.width / 2, size.width),
                       y: clamp(body.y + Theme.Buddy.pillGap + 15, pill.height / 2, size.height))
    }

    // MARK: - Commands from the session

    /// The microphone is open (push to talk or Live), set by the app.
    public var micOpen = false

    public func setLabel(_ label: String, detail: String? = nil) {
        let s = BuddyState(label: label)
        if s == .listening, !micOpen {
            // The brain says "Listening" whenever it has nothing to do. With
            // the mic closed that is idle; "Done" and errors fade on their own.
            if state != .done, state != .error { set(state: .idle, text: "") }
            return
        }
        set(state: s, text: s == .working ? String((detail ?? label).prefix(28)) : (s == .idle ? "" : label))
    }

    public func set(state s: BuddyState, text: String? = nil) {
        let changed = s != state
        pose.time = Self.now  // it stands still while nothing moves; effects start from here
        state = s
        labelText = text ?? s.word
        if changed {
            lastStateChange = Self.now
            Announcer.shared.announce("Freefall is \(labelText.isEmpty ? "idle" : labelText)")
        }
        errorStart = s == .error ? Self.now : nil
        if s == .done { burstStart = Self.now }
        stateReset = (s == .error || s == .done) ? Self.now + 4 : nil
        if s != .waiting, let c = confirm {
            // Never drop a pending confirmation silently: the brain is blocked
            // on the reply. Leaving the waiting state answers no.
            confirm = nil
            onConfirm?(c.id, false)
        }
    }

    /// A state that only decorates (listening, thinking, done). While a
    /// question waits it is skipped, because leaving `.waiting` answers no,
    /// and the user may be saying yes right now.
    public func setUnlessAsking(_ s: BuddyState) {
        if confirm == nil { set(state: s) }
    }

    public func showError(_ text: String) { set(state: .error, text: String(text.prefix(40))) }

    /// `typed` false: show all of it at once. Live's words arrive as a growing
    /// text, and typing it on again at every update would never show the end.
    public func say(_ text: String, typed: Bool = true) {
        var b = Bubble(text: text, style: .say, start: Self.now)
        if !typed { b.start -= b.typeTime }
        bubble = b
    }
    /// The question was answered, or a new request started: it goes now.
    public func dismissQuestion() {
        if bubble?.isQuestion == true { bubble = nil }
    }
    public func transcript(_ text: String) { bubble = Bubble(text: text, style: .transcript, start: Self.now) }

    public func requestConfirm(id: String, summary: String, countdown: Double) {
        confirm = Confirm(id: id, summary: summary, total: max(1, countdown), start: Self.now)
        set(state: .waiting, text: "Waiting for you")
        Announcer.shared.announce("Freefall asks: \(summary). \(Int(countdown)) seconds to answer", high: true)
    }

    public func answerConfirm(_ approved: Bool) {
        guard let c = confirm else { return }
        confirm = nil
        dismissQuestion()  // the read-back asked the same thing
        onConfirm?(c.id, approved)
        set(state: approved ? .working : .idle)
    }

    public func hoverConfirm(_ inside: Bool) {
        guard var c = confirm else { return }
        let t = Self.now
        if inside, c.hoverStart == nil { c.hoverStart = t }
        if !inside, let h = c.hoverStart { c.pausedFor += t - h; c.hoverStart = nil }
        confirm = c
    }

    public func setMicLevel(_ level: Double) { rawLevel = min(1, max(0, level)) }

    public func draw(_ i: Ink) {
        // One panel on each side of a display: a new one takes its place.
        if i.shape == "panel" { ink.removeAll { $0.shape == "panel" && $0.side == i.side && $0.rect == i.rect } }
        ink.append(i)
        while ink.count > 24, let old = ink.first {  // an outline goes with its label
            ink.removeAll { $0.id == old.id || (old.group != nil && $0.group == old.group) }
        }
        pruneInk()
    }

    /// Drop what belonged to marks that are gone.
    private func pruneInk() {
        let ids = Set(ink.map(\.id))
        if inkBox.keys.contains(where: { !ids.contains($0) }) { inkBox = inkBox.filter { ids.contains($0.key) } }
        if let c = inkClose, !ids.contains(c.id) { inkClose = nil }
    }

    /// The area a mark covers on screen: nil while its text is not drawn yet,
    /// or when its clip (the target app's windows) hides all of it.
    func bounds(of i: Ink) -> CGRect? {
        let box: CGRect
        switch i.shape {
        case "label", "callout", "panel": return inkBox[i.id]  // drawn unclipped
        case "arrow":
            guard let e = i.end else { return nil }
            box = CGRect(x: min(i.rect.minX, e.x), y: min(i.rect.minY, e.y),
                         width: abs(e.x - i.rect.minX), height: abs(e.y - i.rect.minY))
        default: box = i.rect.standardized
        }
        guard let clip = i.clip else { return box }
        let seen = clip.map { $0.intersection(box) }.filter { !$0.isNull }
        return seen.isEmpty ? nil : seen.dropFirst().reduce(seen[0]) { $0.union($1) }
    }

    /// The X sits just outside a corner, top left when there is room, so it
    /// never covers a small button that a mark points at. Kept on `screen`.
    static func closeRect(for box: CGRect, on screen: CGRect) -> CGRect {
        let s = closeSide, inner = screen.insetBy(dx: 2, dy: 2)
        for (x, y) in [(box.minX - s + 2, box.minY - s + 2), (box.maxX - 2, box.minY - s + 2),
                       (box.minX - s + 2, box.maxY - 2), (box.maxX - 2, box.maxY - 2)] {
            let r = CGRect(x: x, y: y, width: s, height: s)
            if inner.contains(r) { return r }
        }
        return CGRect(x: min(max(box.minX - s + 2, inner.minX), inner.maxX - s),
                      y: min(max(box.minY - s + 2, inner.minY), inner.maxY - s), width: s, height: s)
    }

    /// Show the X for the mark under the pointer: the smallest one, so a big
    /// one around it does not hide its X. Moving from the mark to its X keeps it up.
    func hoverInk(pointer: CGPoint, on screen: CGRect) {
        if let c = inkClose, c.rect.insetBy(dx: -4, dy: -4).contains(pointer) { return }
        var hit: (id: UUID, box: CGRect)?
        for i in ink.reversed() where i.closable {
            guard let b = bounds(of: i), b.insetBy(dx: -8, dy: -8).contains(pointer) else { continue }
            if let h = hit, h.box.width * h.box.height <= b.width * b.height { continue }
            hit = (id: i.id, box: b)
        }
        let next = hit.map { InkClose(id: $0.id, rect: Self.closeRect(for: $0.box, on: screen)) }
        if next != inkClose { inkClose = next }
    }

    /// The X: remove one mark, with whatever was drawn together with it.
    public func removeInk(_ id: UUID) {
        guard let hit = ink.first(where: { $0.id == id }) else { return }
        ink.removeAll { $0.id == id || (hit.group != nil && $0.group == hit.group) }
        pruneInk()
    }

    /// These marks no longer point at what they were drawn on (MarkWatch):
    /// they fade out now, with whatever was drawn together with them.
    func fadeInk(_ ids: Set<UUID>) {
        guard ink.contains(where: { ids.contains($0.id) }) else { return }
        let groups = Set(ink.filter { ids.contains($0.id) }.compactMap(\.group)), t = Self.now
        ink = ink.map { i in
            guard ids.contains(i.id) || i.group.map({ groups.contains($0) }) == true else { return i }
            var i = i
            i.until = min(i.until, t + i.fade)
            i.closable = false
            return i
        }
        if let c = inkClose, !ink.contains(where: { $0.id == c.id && $0.closable }) { inkClose = nil }
    }

    /// `clear`, and Esc: every drawing goes at once.
    public func clearInk() {
        if !ink.isEmpty { ink.removeAll() }
        pruneInk()
        holdUntil = nil
    }

    /// While set and in the future, the companion stays where it landed
    /// instead of following the pointer (a Guide point).
    public private(set) var holdUntil: Double?

    /// Guide: fly to a target and stay there for `hold` seconds. The user's
    /// real pointer never moves: only the overlay does.
    public func point(to target: CGPoint, hold: Double = BuddyModel.guideInkSeconds) {
        fly(to: target)
        holdUntil = Self.now + hold + (flight?.duration ?? 0)
    }

    /// Fly the tip to a global point; `then` runs 50 ms after landing (the click).
    public func fly(to target: CGPoint, then: (() -> Void)? = nil) {
        let t = Self.now
        holdUntil = nil
        pose.time = t  // published, so a resting overlay wakes for the flight
        if Theme.Motion.reduce {
            pose.tip = target
            flight = nil
            if let then { landing.append((t + 0.15, then)) }
            return
        }
        flight = Flight.plan(from: pose.tip, to: target, at: t)
        if let then, let f = flight { landing.append((f.startTime + f.duration + 0.05, then)) }
    }

    /// Async variant for the executor: returns once the Drop has landed.
    public func flyAndLand(to target: CGPoint) async {
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            DispatchQueue.main.async { self.fly(to: target) { c.resume() } }
        }
    }

    public func clickRipple(at p: CGPoint) { ripple = (p, Self.now) }

    // MARK: - Frame step

    public func advance(pointer: CGPoint, now t: Double = BuddyModel.now) {
        let dt = lastAdvance == 0 ? 1.0 / 60 : min(0.05, t - lastAdvance)
        lastAdvance = t
        var p = pose
        p.time = t
        // mic level: 40 ms attack, 180 ms release
        let tau = rawLevel > micLevel ? 0.04 : 0.18
        let lv = micLevel + (rawLevel - micLevel) * (1 - exp(-dt / tau))
        if abs(lv - micLevel) > 0.002 { micLevel = lv }

        if let f = flight {
            let pz = f.pose(at: t)
            p.tip = pz.point
            p.tilt = pz.tilt
            p.scale = pz.scale
            p.trail = f.trail(at: t).enumerated().map { TrailDot(id: $0.offset, point: $0.element.0, size: $0.element.1, alpha: $0.element.2) }
            if f.finished(at: t) {
                flight = nil
                p.trail = []
                p.tilt = 0
                p.scale = 1
                clickRipple(at: f.end)
            }
        } else if followPointer && state != .working && state != .waiting && !(holdUntil.map { t < $0 } ?? false) {
            // Critically-damped-ish spring toward pointer + rest offset.
            let target = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height)
            let k = 120.0, damp = 2 * sqrt(k) * 0.72
            let ax = k * (target.x - p.tip.x) - damp * velocity.x
            let ay = k * (target.y - p.tip.y) - damp * velocity.y
            velocity = CGPoint(x: velocity.x + ax * dt, y: velocity.y + ay * dt)
            p.tip = CGPoint(x: p.tip.x + velocity.x * dt, y: p.tip.y + velocity.y * dt)
            p.trail = []
        }
        // landing callbacks
        if !landing.isEmpty {
            let due = landing.filter { $0.0 <= t }
            landing.removeAll { $0.0 <= t }
            due.forEach { $0.1() }
        }
        // Idle breathing from 2 s after the last state change. Waiting for the
        // user (idle, paused) it comes to rest after a few breaths.
        let breathing = t - lastStateChange - 2
        let rests = (state == .idle || state == .paused) && breathing >= Self.restingBreaths * Theme.Buddy.breathPeriod
        if !Theme.Motion.reduce, flight == nil, breathing > 0, !rests {
            p.breath = (1 - cos(2 * .pi * (t - lastStateChange - 2) / Theme.Buddy.breathPeriod)) / 2
        } else {
            p.breath = 0
        }
        // error shake: 3 cycles, 6 pt, 0.4 s
        if let e = errorStart, t - e < 0.4, !Theme.Motion.reduce {
            p.shake = 6 * sin((t - e) / 0.4 * 3 * 2 * .pi) * (1 - (t - e) / 0.4)
        } else {
            p.shake = 0
        }
        if let r = stateReset, t > r { stateReset = nil; set(state: .idle, text: "") }
        if let b = bubble, b.expired(at: t) { bubble = nil }
        if let c = confirm, c.remaining(at: t) <= 0 { answerConfirm(false) }  // time-out means no
        if ink.contains(where: { $0.until < t }) {
            ink.removeAll { $0.until < t }
            pruneInk()
        }
        if let h = holdUntil, t >= h { holdUntil = nil; velocity = .zero }
        if let r = ripple, t - r.time > 0.6 { ripple = nil }
        if let b = burstStart, t - b > 0.7 { burstStart = nil }
        // Publish only what changes the picture: every publish redraws the
        // overlay on each display, 60 times a second.
        var still = p
        still.time = pose.time
        if still != pose || animates(at: t) { pose = p }
    }

    /// Breaths an idle or paused companion takes before it rests.
    static let restingBreaths = 3.0

    /// Whether something on the overlay moves with the time alone.
    func animates(at t: Double) -> Bool {
        if flight != nil || ripple != nil || burstStart != nil || confirm != nil { return true }
        if state == .listening || state == .thinking || bubble?.style == .say { return true }
        return ink.contains { $0.until - t < $0.fade }
    }

    /// Nothing moves and nothing can be clicked: the overlay may look less often.
    var resting: Bool {
        state == .idle && !followPointer && landing.isEmpty && ink.isEmpty && holdUntil == nil && !animates(at: Self.now)
            && Self.now - lastStateChange > 2 + Self.restingBreaths * Theme.Buddy.breathPeriod
    }
}

/// VoiceOver announcements, throttled to one per 1.5 s (high priority skips the throttle).
public final class Announcer {
    public static let shared = Announcer()
    var last: Double = 0
    public func announce(_ text: String, high: Bool = false) {
        let t = CACurrentMediaTime()
        guard high || t - last > 1.5 else { return }
        last = t
        let priority: NSAccessibilityPriorityLevel = high ? .high : .medium
        NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested,
                             userInfo: [.announcement: text, .priority: priority.rawValue])
    }
}
