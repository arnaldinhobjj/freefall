import AppKit
import Combine
import SwiftUI

/// Transparent panel covering one screen at screen-saver level. Click-through
/// everywhere except over a pill (stop, cancel, now): `OverlayController`
/// turns mouse events on only while the pointer is over one. Never activates
/// Freefall. `sharingType = .none` keeps it out of ScreenCaptureKit unless the
/// user lets the model see Freefall.
final class OverlayPanel: NSPanel {
    let displayID: CGDirectDisplayID

    init(screen: NSScreen, displayID: CGDirectDisplayID) {
        self.displayID = displayID
        super.init(contentRect: screen.frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        level = .screenSaver
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        ignoresMouseEvents = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        becomesKeyOnlyIfNeeded = true
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        sharingType = .none
        setFrame(screen.frame, display: false)
    }
    /// Drive mode lets clicks through this window only while it ignores mouse events.
    override var ignoresMouseEvents: Bool {
        didSet { OwnWindows.set(windowNumber, ignoresMouseEvents: ignoresMouseEvents) }
    }
    /// Never: with the keyboard here, a Return meant for the app in front could
    /// approve a payment. The pill and a note's X take clicks without it.
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

struct PillFrameKey: PreferenceKey {
    static var defaultValue: CGRect = .null
    static func reduce(value: inout CGRect, nextValue: () -> CGRect) {
        let n = nextValue()
        if !n.isNull { value = n }
    }
}

/// Everything drawn on one screen: ink, trail, ripple, buddy, bubble, pill.
struct OverlayRootView: View {
    @ObservedObject var model: BuddyModel
    /// Quartz origin of this screen (global points, top-left).
    let origin: CGPoint
    let size: CGSize

    func local(_ p: CGPoint) -> CGPoint { CGPoint(x: p.x - origin.x, y: p.y - origin.y) }

    var body: some View {
        let pose = model.pose
        let tip = local(pose.tip)
        let center = CGPoint(x: tip.x + Theme.Buddy.tipToCenter.width, y: tip.y + Theme.Buddy.tipToCenter.height)
        let screen = CGRect(origin: origin, size: size)
        // An approval shows even with "Show the buddy" off: nobody can answer
        // a card they cannot see.
        let showsPill = (model.visible || model.confirm != nil)
            && BuddyModel.pillScreen(tip: pose.tip, screens: model.screens) == screen
        let onThisScreen = CGRect(origin: .zero, size: size).insetBy(dx: -60, dy: -60).contains(tip)
        ZStack(alignment: .topLeading) {
            Color.clear
            if !model.ink.isEmpty {
                // A fixed time unless something is fading: marks stay up for long,
                // and laying out their text 60 times a second would be waste.
                let fading = model.ink.contains { $0.until - pose.time < $0.fade }
                InkLayer(model: model, inks: model.ink, origin: origin, time: fading ? pose.time : 0)
            }
            if let c = model.inkClose, CGRect(origin: origin, size: size).contains(CGPoint(x: c.rect.midX, y: c.rect.midY)) {
                InkCloseButton { model.removeInk(c.id) }
                    .frame(width: c.rect.width, height: c.rect.height)
                    .position(local(CGPoint(x: c.rect.midX, y: c.rect.midY)))
            }
            if !pose.trail.isEmpty && !Theme.Motion.reduce {
                Canvas { ctx, _ in
                    for d in pose.trail {
                        let p = local(d.point)
                        ctx.fill(Path(ellipseIn: CGRect(x: p.x - d.size / 2, y: p.y - d.size / 2, width: d.size, height: d.size)),
                                 with: .color(Theme.Palette.canopy.opacity(d.alpha)))
                    }
                }
                .allowsHitTesting(false)
            }
            if let r = model.ripple {
                let k = max(0, (pose.time - r.time) / 0.6)
                Circle().stroke(Theme.Palette.canopy, lineWidth: 2)
                    .frame(width: 26, height: 26)
                    .scaleEffect(0.4 + 1.2 * k)
                    .opacity(max(0, 0.7 * (1 - k)))
                    .position(local(r.point))
                    .allowsHitTesting(false)
            }
            if model.visible && onThisScreen {
                BuddyView(state: model.state, micLevel: model.micLevel, time: pose.time, breath: pose.breath,
                          burst: model.burstStart.map { pose.time - $0 })
                    .scaleEffect(pose.scale, anchor: UnitPoint(x: 16 / 28, y: 16 / 28))
                    .rotationEffect(.degrees(pose.tilt), anchor: UnitPoint(x: 16 / 28, y: 16 / 28))
                    .position(x: tip.x - 3 + 14 + pose.shake, y: tip.y - 3 + 14)
                    .allowsHitTesting(false)
                if let b = model.bubble {
                    let flip = center.x + 24 + 240 > size.width
                    let w: CGFloat = 264, h = SpeechBubble.maxHeight
                    // It rises from the buddy, clear of the pill below it; near the top it hangs down.
                    let up = center.y > h, reach = h / 2 - BubbleShape.tailInset
                    // Tail tip sits 16 pt from the body centre (bubble edge 24 pt).
                    let x = flip ? center.x - 16 - w / 2 : center.x + 16 + w / 2
                    SpeechBubble(bubble: b, time: pose.time, tailOnLeft: !flip, growsUp: up)
                        .frame(width: w, height: h, alignment: Alignment(horizontal: flip ? .trailing : .leading, vertical: up ? .bottom : .top))
                        .position(x: x, y: up ? center.y - reach : center.y + reach)
                        .allowsHitTesting(false)
                }
            }
            if showsPill {
                // Pill: centred on the body centre, its centre 22 pt + half height below it,
                // and always all on screen (its size is the last one drawn).
                let pill = model.pillRect?.size ?? CGSize(width: 420, height: 34)
                let at = BuddyModel.pillCenter(body: center, pill: pill, screen: size)
                PillContent(model: model, time: pose.time)
                    .background(GeometryReader { g in
                        Color.clear.preference(key: PillFrameKey.self, value: g.frame(in: .named("overlay")))
                    })
                    .frame(width: 600, height: 60)
                    .position(at)
            }
        }
        .coordinateSpace(name: "overlay")
        .frame(width: size.width, height: size.height)
        .onPreferenceChange(PillFrameKey.self) { r in
            if !r.isNull {
                model.pillRect = r.offsetBy(dx: origin.x, dy: origin.y)
            } else if let p = model.pillRect, screen.intersects(p) {  // not when it moved to another display
                model.pillRect = nil
            }
        }
        .accessibilityHidden(model.confirm == nil)
    }
}

/// All ink on one screen, drawn in one canvas. Shapes are clipped to their
/// `clip` rects (the target app's windows); labels are not, so a label next
/// to a window edge stays readable.
struct InkLayer: View {
    /// Not observed: only told where text marks landed.
    let model: BuddyModel
    let inks: [BuddyModel.Ink]
    let origin: CGPoint
    let time: Double

    var body: some View {
        Canvas { ctx, size in
            for ink in inks {
                var c = ctx
                c.opacity = ink.opacity(at: time)
                let r = ink.rect.offsetBy(dx: -origin.x, dy: -origin.y)
                if let clip = ink.clip, !["label", "callout", "panel"].contains(ink.shape) {
                    var p = Path()
                    for w in clip { p.addRect(w.offsetBy(dx: -origin.x, dy: -origin.y)) }
                    c.clip(to: p)
                }
                switch ink.shape {
                case "circle":
                    c.stroke(Path(ellipseIn: r), with: .color(ink.color), lineWidth: 3)
                case "highlight":
                    let p = Path(roundedRect: r.insetBy(dx: -3, dy: -3), cornerRadius: 6)
                    c.fill(p, with: .color(ink.color.opacity(0.14)))
                    c.stroke(p, with: .color(ink.color), lineWidth: 2.5)
                case "arrow":
                    guard let e = ink.end else { continue }
                    Self.arrow(&c, from: r.origin, to: CGPoint(x: e.x - origin.x, y: e.y - origin.y), color: ink.color)
                case "label":
                    // On the display its target is on, like a callout: labels are
                    // kept inside the canvas, so another display would show a copy.
                    guard CGRect(origin: .zero, size: size).contains(CGPoint(x: r.midX, y: r.midY)) else { continue }
                    place(ink.id, Self.label(&c, ink.text ?? "", near: r, size: size, color: ink.color))
                case "callout":
                    // Every display's canvas gets the same inks: draw a callout
                    // only on the display its anchor is on.
                    guard CGRect(origin: .zero, size: size).contains(CGPoint(x: r.minX, y: r.minY)) else { continue }
                    place(ink.id, Self.callout(&c, ink.text ?? "", at: CGPoint(x: r.minX, y: r.minY), textSize: ink.size,
                                               side: ink.side, canvas: size, color: ink.color))
                case "path":
                    let pts = ink.points.map { CGPoint(x: $0.x - origin.x, y: $0.y - origin.y) }
                    c.stroke(Self.stroke(pts), with: .color(ink.color),
                             style: StrokeStyle(lineWidth: 3.5, lineCap: .round, lineJoin: .round))
                case "panel":
                    guard CGRect(origin: .zero, size: size).contains(CGPoint(x: r.midX, y: r.midY)) else { continue }
                    place(ink.id, Self.panel(&c, title: ink.title ?? "", text: ink.text ?? "", side: ink.side,
                                             canvas: size, color: ink.color))
                case "text":
                    c.draw(c.resolve(Text(ink.text ?? "").font(Theme.Typography.headline).foregroundColor(ink.color)),
                           at: CGPoint(x: r.midX, y: r.midY))
                default:  // rect (inspect)
                    c.stroke(Path(roundedRect: r, cornerRadius: 6), with: .color(ink.color),
                             style: StrokeStyle(lineWidth: 2, dash: [6, 4]))
                }
            }
        }
        .allowsHitTesting(false)
    }

    private func place(_ id: UUID, _ box: CGRect?) {
        guard let b = box?.offsetBy(dx: origin.x, dy: origin.y), model.inkBox[id] != b else { return }
        model.inkBox[id] = b
    }

    static func arrow(_ c: inout GraphicsContext, from a: CGPoint, to b: CGPoint, color: Color) {
        let angle = atan2(b.y - a.y, b.x - a.x), head: CGFloat = 14
        var line = Path()
        line.move(to: a)
        line.addLine(to: CGPoint(x: b.x - cos(angle) * head * 0.6, y: b.y - sin(angle) * head * 0.6))
        c.stroke(line, with: .color(color), style: StrokeStyle(lineWidth: 3, lineCap: .round))
        var tip = Path()
        tip.move(to: b)
        tip.addLine(to: CGPoint(x: b.x - cos(angle - .pi / 7) * head, y: b.y - sin(angle - .pi / 7) * head))
        tip.addLine(to: CGPoint(x: b.x - cos(angle + .pi / 7) * head, y: b.y - sin(angle + .pi / 7) * head))
        tip.closeSubpath()
        c.fill(tip, with: .color(color))
    }

    /// A smooth line through the points, like a pen stroke: curves that meet
    /// halfway between them. Two points make a straight line.
    static func stroke(_ p: [CGPoint]) -> Path {
        var path = Path()
        guard let first = p.first, let last = p.last, p.count > 1 else { return path }
        path.move(to: first)
        for i in 1..<max(1, p.count - 1) {
            let mid = CGPoint(x: (p[i].x + p[i + 1].x) / 2, y: (p[i].y + p[i + 1].y) / 2)
            path.addQuadCurve(to: mid, control: p[i])
        }
        path.addLine(to: last)
        return path
    }

    /// A card at the left or right edge, halfway down the screen.
    static func panel(_ c: inout GraphicsContext, title: String, text: String, side: String?, canvas: CGSize,
                      color: Color) -> CGRect? {
        guard !text.isEmpty else { return nil }
        let inner = CGSize(width: 268, height: max(80, canvas.height * 0.7))
        let head = c.resolve(Text(title).font(.system(size: 16, weight: .bold)).foregroundColor(.white))
        let body = c.resolve(Text(text).font(.system(size: 14)).foregroundColor(.white))
        let hs = head.measure(in: CGSize(width: inner.width, height: 48)), bs = body.measure(in: inner)
        let w = inner.width + 32, h = hs.height + bs.height + 40, edge: CGFloat = 24
        let box = CGRect(x: side == "left" ? edge : canvas.width - w - edge, y: (canvas.height - h) / 2, width: w, height: h)
        let card = Path(roundedRect: box, cornerRadius: 14)
        c.fill(card, with: .color(Color(red: 0.11, green: 0.12, blue: 0.15).opacity(0.94)))
        c.stroke(card, with: .color(color), lineWidth: 2)
        c.draw(head, in: CGRect(x: box.minX + 16, y: box.minY + 14, width: inner.width, height: hs.height))
        c.draw(body, in: CGRect(x: box.minX + 16, y: box.minY + 14 + hs.height + 8, width: inner.width, height: bs.height))
        return box
    }

    /// A callout: a rounded text box beside an anchor point, with a short
    /// pointer line to it. It flips to the other side when it would leave
    /// the screen, and stays inside the canvas.
    static func callout(_ c: inout GraphicsContext, _ text: String, at p: CGPoint, textSize: String?, side: String?,
                        canvas: CGSize, color: Color) -> CGRect? {
        guard !text.isEmpty else { return nil }
        let pt: CGFloat = textSize == "small" ? 13 : textSize == "large" ? 22 : 16
        let t = c.resolve(Text(text).font(.system(size: pt, weight: .semibold)).foregroundColor(.white))
        let m = t.measure(in: CGSize(width: 340, height: 200))
        let w = m.width + 24, h = m.height + 14, gap: CGFloat = 18
        var s = side ?? "below"
        func box(_ s: String) -> CGRect {
            switch s {
            case "above": return CGRect(x: p.x - w / 2, y: p.y - gap - h, width: w, height: h)
            case "left": return CGRect(x: p.x - gap - w, y: p.y - h / 2, width: w, height: h)
            case "right": return CGRect(x: p.x + gap, y: p.y - h / 2, width: w, height: h)
            default: return CGRect(x: p.x - w / 2, y: p.y + gap, width: w, height: h)
            }
        }
        let flip = ["above": "below", "below": "above", "left": "right", "right": "left"]
        let bounds = CGRect(origin: .zero, size: canvas).insetBy(dx: 8, dy: 8)
        if !bounds.contains(box(s)), let other = flip[s], bounds.contains(box(other)) { s = other }
        var b = box(s)
        b.origin.x = min(max(bounds.minX, b.minX), bounds.maxX - w)
        b.origin.y = min(max(bounds.minY, b.minY), bounds.maxY - h)
        var line = Path()
        line.move(to: p)
        line.addLine(to: CGPoint(x: min(max(p.x, b.minX), b.maxX), y: min(max(p.y, b.minY), b.maxY)))
        c.stroke(line, with: .color(color), lineWidth: 2)
        c.fill(Path(ellipseIn: CGRect(x: p.x - 4, y: p.y - 4, width: 8, height: 8)), with: .color(color))
        c.fill(Path(roundedRect: b, cornerRadius: 10), with: .color(color))
        c.draw(t, in: b.insetBy(dx: 12, dy: 7))
        return b
    }

    /// A bubble below the target (above it near the bottom edge), kept on screen.
    static func label(_ c: inout GraphicsContext, _ text: String, near r: CGRect, size: CGSize, color: Color) -> CGRect? {
        guard !text.isEmpty else { return nil }
        let t = c.resolve(Text(text).font(Theme.Typography.headline).foregroundColor(.white))
        let m = t.measure(in: CGSize(width: 280, height: 60))
        let w = m.width + 20, h = m.height + 10
        let below = r.maxY + 10 + h < size.height
        let x = min(max(8, r.midX - w / 2), size.width - w - 8)
        let y = below ? r.maxY + 10 : r.minY - 10 - h
        let box = CGRect(x: x, y: y, width: w, height: h)
        c.fill(Path(roundedRect: box, cornerRadius: h / 2), with: .color(color))
        c.draw(t, in: box.insetBy(dx: 10, dy: 5))
        return box
    }
}

/// The X that clears one mark.
struct InkCloseButton: View {
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            Image(systemName: "xmark")
                .font(.system(size: 9, weight: .bold))
                .foregroundColor(.white)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Circle().fill(Color.black.opacity(0.75)))
                .overlay(Circle().stroke(Color.white.opacity(0.8), lineWidth: 1))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Clear this note")
    }
}

/// Confirmation pill when a confirm is pending, else the label pill.
struct PillContent: View {
    @ObservedObject var model: BuddyModel
    let time: Double
    var body: some View {
        Group {
            if let c = model.confirm {
                ConfirmPill(summary: c.summary, remaining: c.remaining(at: time), total: c.total, hovering: c.hoverStart != nil,
                            onApprove: { model.answerConfirm(true) }, onCancel: { model.answerConfirm(false) })
                    .onHover { model.hoverConfirm($0) }
            } else if model.state != .idle && !model.labelText.isEmpty {
                LabelPill(state: model.state, text: model.labelText, time: time, onStop: { model.onStop?() })
            }
        }
        .animation(Theme.Motion.snappy, value: model.state)
    }
}

/// Takes the first click although its window never becomes key.
final class OverlayHostingView: NSHostingView<OverlayRootView> {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

/// Owns the overlay windows and steps the model at 60 Hz.
public final class OverlayController {
    public let model: BuddyModel
    var panels: [OverlayPanel] = []
    var timer: Timer?
    var observer: NSObjectProtocol?
    private var wake: AnyCancellable?
    /// Steps per second drop to 10 while nothing moves (`BuddyModel.resting`).
    static let fast = 1.0 / 60, slow = 0.1

    public init(model: BuddyModel = BuddyModel()) {
        self.model = model
    }

    public func show() {
        rebuild()
        schedule(Self.fast)
        // Any change of the model ends the slow steps at once.
        wake = model.objectWillChange.sink { [weak self] in
            DispatchQueue.main.async {
                guard let self, let t = self.timer, t.timeInterval > Self.fast * 2 else { return }
                self.schedule(Self.fast)
            }
        }
        if observer == nil {
            observer = NotificationCenter.default.addObserver(
                forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
            ) { [weak self] _ in self?.rebuild() }
        }
    }

    private func schedule(_ interval: Double) {
        timer?.invalidate()
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.step() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    public func hide() {
        wake = nil
        timer?.invalidate()
        timer = nil
        panels.forEach { $0.orderOut(nil) }
        OwnWindows.setTakingClicks([])
    }

    /// Let the model see Freefall: include the overlay in screen capture.
    public func setVisibleToCapture(_ on: Bool) {
        visibleToCapture = on
        panels.forEach { $0.sharingType = on ? .readOnly : .none }
    }

    /// True when the user lets the model see Freefall: then anything on the
    /// pill can reach the model through a frame.
    public private(set) var visibleToCapture = false

    /// Window numbers to exclude from capture by id (belt and braces).
    public var windowNumbers: [Int] { panels.map(\.windowNumber) }

    func rebuild() {
        for p in panels {
            p.orderOut(nil)
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: false)  // the number may go to another window of ours
        }
        model.screens = Displays.all().map { CGRect(x: $0.x, y: $0.y, width: $0.widthPt, height: $0.heightPt) }
        panels = NSScreen.screens.map { screen in
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? CGMainDisplayID()
            let p = OverlayPanel(screen: screen, displayID: id)
            p.sharingType = visibleToCapture ? .readOnly : .none
            let b = CGDisplayBounds(id)
            let host = OverlayHostingView(rootView: OverlayRootView(model: model, origin: b.origin, size: b.size))
            p.contentView = host
            p.orderFrontRegardless()
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: p.ignoresMouseEvents)
            return p
        }
    }

    func step() {
        let pointer = Displays.pointer
        model.advance(pointer: pointer)
        let screen = panels.map { CGDisplayBounds($0.displayID) }.first { $0.contains(pointer) }
        if let screen { model.hoverInk(pointer: pointer, on: screen) }
        // Clicks pass through except over a pill or a note's X.
        let pill = model.pillRect?.insetBy(dx: -2, dy: -2)
        // The pill takes clicks once the pointer reaches it, so drive mode
        // treats it as a window on top even while the panel lets clicks through.
        let targets = [pill, model.inkClose?.rect].compactMap { $0 }
        OwnWindows.setTakingClicks(targets)
        let overTarget = targets.contains { $0.contains(pointer) }
        for p in panels where p.ignoresMouseEvents == overTarget {
            p.ignoresMouseEvents = !overTarget
        }
        if let t = timer, model.resting, t.timeInterval < Self.slow { schedule(Self.slow) }
    }
}
