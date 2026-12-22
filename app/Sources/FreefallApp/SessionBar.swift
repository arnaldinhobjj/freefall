import AppKit
import CoreGraphics
import FreefallClient
import FreefallCore
import SwiftUI

/// Freefall on screen: it lives in the notch. The notch grows a little to
/// each side, with the cloud on its left and a status dot on its right.
/// Clicking it opens the bar downward out of the notch: type or talk, see
/// what it is doing right now in plain words, stop it. The bar folds back
/// into the notch when Freefall gets to work, on Esc or the × button, and
/// when you click elsewhere. Settings and History are in the bar's ··· menu.
/// On a screen without a notch it is a black tab of the same shape hanging
/// from the top edge.
struct SessionBar: View {
    @ObservedObject var state: AppState
    /// Shared with the app, so ⌃⌥Space can open the full bar.
    @ObservedObject var model: SessionBarModel
    /// Stop and exit: the logo's Stop, like Esc twice.
    var endSession: () -> Void = {}
    var openSettings: () -> Void = {}
    var openHistory: () -> Void = {}
    var hide: () -> Void = {}
    @State var hovering = false
    @FocusState var askFocused: Bool

    var body: some View {
        Group {
            if model.collapsed { logo } else { bar }
        }
        .animation(Theme.Motion.snappy, value: model.collapsed)
        .onChange(of: model.collapsed) { _, c in if !c { askFocused = true } }
        // Back to just the cloud when Freefall gets to work (a task, the mic or Live).
        // It stays the cloud afterwards: the cloud is Freefall's only presence.
        .onChange(of: state.current?.id) { _, _ in if isActive { model.collapsed = true } }
        .onChange(of: state.listening) { _, _ in if isActive { model.collapsed = true } }
        .onChange(of: state.live) { _, _ in if isActive { model.collapsed = true } }
    }

    var isActive: Bool { SessionBarModel.isActive(state) }

    /// How far the notch grows to each side while folded.
    static let wing: CGFloat = 38
    /// Width of the open bar.
    static let openWidth: CGFloat = 520

    /// The black notch shape: square against the top edge, round below.
    func notchShape(radius: CGFloat) -> UnevenRoundedRectangle {
        UnevenRoundedRectangle(topLeadingRadius: 0, bottomLeadingRadius: radius,
                               bottomTrailingRadius: radius, topTrailingRadius: 0, style: .continuous)
    }

    /// Freefall's only presence on screen: the notch, a little wider, with the
    /// cloud on its left (coloured by what it is doing, breathing while it
    /// works) and a status dot on its right. Click it for the bar; while
    /// Freefall is active, hover shows Stop in place of the dot.
    var logo: some View {
        let notch = model.notch
        return HStack(spacing: 0) {
            TimelineView(.animation(minimumInterval: 1 / 30, paused: !isActive || Theme.Motion.reduce)) { ctx in
                let t = ctx.date.timeIntervalSinceReferenceDate
                let pulse = Theme.Motion.reduce || !isActive ? 1 : 1 + 0.08 * sin(t * 2 * .pi / Theme.Buddy.breathPeriod)
                Image(systemName: "cloud.fill")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(Theme.Gradient.body(for: state.label))
                    .scaleEffect(pulse)
            }
            .frame(width: Self.wing)
            Spacer(minLength: 0)
            Group {
                if hovering && isActive {
                    Button(action: endSession) {
                        RoundedRectangle(cornerRadius: 1.5).fill(.white).frame(width: 6, height: 6)
                            .frame(width: 18, height: 18).background(Circle().fill(P.cutaway))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Stop Freefall")
                    .help("Stop and exit (or press Esc twice, or ⌃⌥Space)")
                } else if state.liveMuted {
                    Image(systemName: "mic.slash.fill").font(.system(size: 10, weight: .semibold)).foregroundStyle(P.hold)
                } else {
                    Circle().fill(statusText.1).frame(width: 6, height: 6)
                }
            }
            .frame(width: Self.wing)
        }
        .frame(width: notch.real ? notch.width + 2 * Self.wing : notch.width, height: notch.height)
        .background(notchShape(radius: 10).fill(.black))
        .contentShape(Rectangle())
        .onTapGesture { model.collapsed = false }
        .onHover { hovering = $0 }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Freefall, \(statusText.0)")
        .help(nowLine?.text ?? "Freefall: \(statusText.0). Click to open.")
    }

    /// The open bar: black like the notch and hanging from it. Its top row
    /// sits at menu bar height, to the left and right of the notch.
    var bar: some View {
        VStack(alignment: .leading, spacing: 10) {
            topRow.frame(height: model.notch.height)
            askRow
            if let line = nowLine {
                HStack(spacing: 8) {
                    StepGlyph(status: line.status)
                    Text(line.text).font(T.body).foregroundStyle(P.ink).lineLimit(2)
                    Spacer(minLength: 0)
                }
                .accessibilityElement(children: .combine)
                .transition(.opacity)
            }
            if let reply = state.lastReply {
                Text(reply).font(T.body).foregroundStyle(P.ink).lineLimit(8)
                    .fixedSize(horizontal: false, vertical: true)
                    .help(reply)
                    .accessibilityLabel("Freefall said: \(reply)")
            }
            if let note = state.brainNote, state.status != .connected {
                Text(note).font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
            if state.live && !CGPreflightScreenCaptureAccess() {
                Text("Screen Recording is off. If Freefall is already listed in Settings, remove it with − and add it again.")
                    .font(T.caption).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 14)
        .padding(.bottom, 14)
        .frame(width: Self.openWidth)
        .background(notchShape(radius: 22).fill(.black))
        .clipShape(notchShape(radius: 22))
        .animation(Theme.Motion.soft, value: nowLine?.text)
        // ⌘D while the bar has the keyboard: a key equivalent of this window,
        // not a global hotkey, so other apps keep theirs.
        .background {
            Button("Switch between voice and typing", action: switchInput)
                .keyboardShortcut("d", modifiers: .command)
                .buttonStyle(.plain).opacity(0).accessibilityHidden(true)
        }
        .onExitCommand { model.collapsed = true }  // Esc twice anywhere still stops everything
        .onAppear { askFocused = true }
    }

    func switchInput() {
        let next = SessionBarModel.switchInput(live: state.live, muted: state.micMuted, focused: askFocused)
        state.setMicMuted(next.muted)
        askFocused = next.focused
    }

    // MARK: - Rows

    var topRow: some View {
        HStack(spacing: 0) {
            topLeft.frame(maxWidth: .infinity, alignment: .leading)
            // Nothing is drawn where the notch is.
            Color.clear.frame(width: model.notch.real ? model.notch.width + 12 : 8, height: 1)
            topRight.frame(maxWidth: .infinity, alignment: .trailing)
        }
    }

    var topLeft: some View {
        HStack(spacing: 8) {
            DropMark(size: 16)
            HStack(spacing: 5) {
                Circle().fill(statusText.1).frame(width: 6, height: 6)
                Text(statusText.0).font(T.label).foregroundStyle(P.ink).lineLimit(1).fixedSize()
            }
            .accessibilityElement(children: .combine)
            if state.status == .connected {
                Text(state.menuBarTitle).font(T.caption).foregroundStyle(P.ink3).lineLimit(1)
                    .help(state.sendingText)
            }
        }
    }

    var topRight: some View {
        HStack(spacing: 8) {
            Text("Live").font(T.label).foregroundStyle(P.ink2)
            Toggle("", isOn: Binding(get: { state.live }, set: { state.setLive($0); state.liveByDefault = $0 }))
                .toggleStyle(.switch).controlSize(.mini).labelsHidden()
                .accessibilityLabel("Live mode")
            Menu {
                Button("Settings…", action: openSettings)
                Button("History", action: openHistory)
                Divider()
                Button("Quit Freefall") { NSApp.terminate(nil) }
            } label: {
                Image(systemName: "ellipsis").font(.system(size: 12, weight: .semibold)).foregroundStyle(P.ink2)
            }
            .menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden).fixedSize()
            .accessibilityLabel("More")
            Button { model.collapsed = true } label: {
                Image(systemName: "xmark").font(.system(size: 10, weight: .bold)).foregroundStyle(P.ink3)
                    .frame(width: 18, height: 18)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Close")
            .help("Back to the notch (Esc). Hold \(Freefall.talkShortcut) to talk.")
        }
    }

    var askRow: some View {
        HStack(spacing: 8) {
            Button { state.listening ? state.stopListening() : state.startListening() } label: {
                ZStack {
                    Circle().fill(state.listening ? P.canopy : Color.clear)
                    Circle().stroke(state.listening ? Color.clear : P.canopy, lineWidth: 1.2)
                    Image(systemName: "mic.fill").font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(state.listening ? .white : P.canopy)
                }
                .frame(width: 30, height: 30)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(state.listening ? "Stop listening" : "Talk")
            .help("Talk: hold \(Freefall.talkShortcut) from any app")
            TextField(state.liveMuted ? "Type what to do" : state.live ? "Talk, or type what to do" : "Ask Freefall to do something",
                      text: $state.draft)
                .textFieldStyle(.plain)
                .font(.system(size: 15))
                .foregroundStyle(P.ink)
                .focused($askFocused)
                .onSubmit { state.ask(state.draft) }
            if state.live { muteButton }
            if state.current != nil {
                Button { state.stop() } label: {
                    HStack(spacing: 5) {
                        RoundedRectangle(cornerRadius: 1.5).fill(.white).frame(width: 8, height: 8)
                        Text("Stop").font(T.label).foregroundStyle(.white)
                    }
                    .padding(.horizontal, 10).frame(height: 26)
                    .background(Capsule().fill(P.cutaway))
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Stop task")
                .help("Stop (or press Esc twice)")
            } else {
                Keycap(text: Freefall.talkShortcut).help("Hold to talk from any app")
            }
        }
        .padding(.leading, 6).padding(.trailing, 8)
        .frame(height: 44)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.white.opacity(0.10)))
    }

    /// Mutes the microphone while Live stays on, to type without being heard.
    var muteButton: some View {
        Button { state.setMicMuted(!state.micMuted) } label: {
            HStack(spacing: 5) {
                Image(systemName: state.micMuted ? "mic.slash.fill" : "mic").font(.system(size: 12, weight: .semibold))
                if state.micMuted { Text("Muted").font(T.label) }
            }
            .foregroundStyle(state.micMuted ? P.hold : P.ink2)
            .padding(.horizontal, 8).frame(height: 26)
            .background(Capsule().fill(state.micMuted ? P.hold.opacity(0.2) : Color.clear))
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(state.micMuted ? "Unmute microphone" : "Mute microphone")
        .help(state.micMuted ? "Live is on but hears nothing. Click to unmute (⌘D)" : "Mute the microphone; Live stays on (⌘D)")
    }

    // MARK: - Words

    var statusText: (String, Color) {
        switch state.status {
        case .off: return ("Not connected", P.ink3)
        case .connecting: return ("Connecting", P.hold)
        case .unreachable: return ("Not reachable", P.cutaway)
        case .connected:
            let s = state.menuBarActivity.displayLabel
            if s == .listening && state.liveMuted { return ("Muted", P.hold) }
            return s == .idle ? ("Ready", P.landed) : (s.word, s.dot)
        }
    }

    /// What it is doing now: the current task's latest step in plain words, or
    /// the task itself before its first step. Nil when nothing runs.
    var nowLine: (status: Step.Status, text: String)? {
        guard let t = state.current else { return nil }
        if let s = t.steps.last(where: { $0.status == .active || $0.status == .waiting }) ?? t.steps.last {
            let n = (t.steps.firstIndex(where: { $0.id == s.id }) ?? 0) + 1
            return (s.status, "\(t.title): step \(n), \(s.text)")
        }
        return (.active, t.title)
    }
}

/// The notch Freefall lives in, in screen coordinates (y grows upward).
struct Notch: Equatable {
    var width: CGFloat
    var height: CGFloat
    /// The notch's centre line.
    var midX: CGFloat
    /// The top edge of its screen.
    var top: CGFloat
    /// False on a screen without a notch: Freefall then draws a tab of this size.
    var real: Bool

    /// The tab's width on a screen without a notch.
    static let tabWidth: CGFloat = 190

    /// The notch of a screen from its frame, its top safe area inset and the
    /// two menu bar areas beside the notch. Without a notch: a tab as tall as
    /// the menu bar (`menuBar`, 0 when the menu bar hides itself).
    static func measure(frame: NSRect, safeTop: CGFloat, left: NSRect?, right: NSRect?, menuBar: CGFloat) -> Notch {
        if safeTop > 0, let left, let right, right.minX > left.maxX {
            return Notch(width: right.minX - left.maxX, height: safeTop, midX: (left.maxX + right.minX) / 2,
                         top: frame.maxY, real: true)
        }
        return Notch(width: tabWidth, height: max(24, min(menuBar, 40)), midX: frame.midX, top: frame.maxY, real: false)
    }

    /// The notch of the built-in screen when it has one, else a tab on the screen with the menu bar.
    static func current() -> Notch {
        let screens = NSScreen.screens
        guard let s = screens.first(where: { $0.safeAreaInsets.top > 0 }) ?? screens.first ?? NSScreen.main else {
            return Notch(width: tabWidth, height: 24, midX: 0, top: 0, real: false)
        }
        return measure(frame: s.frame, safeTop: s.safeAreaInsets.top, left: s.auxiliaryTopLeftArea,
                       right: s.auxiliaryTopRightArea, menuBar: s.frame.maxY - s.visibleFrame.maxY)
    }
}

/// Whether the bar is folded into the notch, and where the notch is.
final class SessionBarModel: ObservableObject {
    @Published var collapsed: Bool
    @Published var notch: Notch
    init(collapsed: Bool = false, notch: Notch = .current()) {
        self.collapsed = collapsed
        self.notch = notch
    }

    /// Freefall is active while a task runs, the microphone is open or Live is on.
    static func isActive(_ s: AppState) -> Bool { s.current != nil || s.listening || s.live }

    /// ⌘D: from voice to typing (cursor in the field, Live muted) and back
    /// (Live hears again, the field lets go). The bar opens with the cursor in
    /// its field, so in Live it is typing only once muted. With Live off
    /// nothing listens on its own: only the cursor moves.
    static func switchInput(live: Bool, muted: Bool, focused: Bool) -> (muted: Bool, focused: Bool) {
        let typing = focused && (muted || !live)
        return typing ? (muted: false, focused: false) : (muted: live || muted, focused: true)
    }
}

/// A panel over the notch that takes typing without making Freefall the front
/// app, so the app you work in stays in front and keeps the keyboard for tasks.
final class SessionPanel: NSPanel {
    let model: SessionBarModel

    /// `content` resizes the panel to fit (preferredContentSize). The panel is
    /// pinned to the top edge of the screen, centred on the notch and above the
    /// menu bar: it cannot be dragged, the bar opens downward out of the notch
    /// and folds back into it, and it finds the notch again when displays change.
    init(content: NSHostingController<some View>, model: SessionBarModel) {
        self.model = model
        model.notch = .current()  // displays may have changed since the model was made
        content.sizingOptions = [.preferredContentSize]
        super.init(contentRect: NSRect(origin: .zero, size: content.view.fittingSize),
                   styleMask: [.nonactivatingPanel, .borderless, .fullSizeContentView],
                   backing: .buffered, defer: false)
        isFloatingPanel = true
        // Above the menu bar, so the shape joins the notch.
        level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.mainMenuWindow)) + 3)
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        isMovable = false
        hidesOnDeactivate = false
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        // The shape is black in both themes, so its text is always the dark theme's.
        appearance = NSAppearance(named: .darkAqua)
        contentViewController = content
        NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self else { return }
            self.model.notch = .current()
            self.setFrame(self.frame, display: true)
        }
    }

    /// Where a panel of `size` goes: flush with the top edge, centred on the notch.
    static func pinnedOrigin(size: NSSize, notch: Notch) -> NSPoint {
        NSPoint(x: (notch.midX - size.width / 2).rounded(), y: (notch.top - size.height).rounded())
    }

    override func setFrame(_ r: NSRect, display: Bool) {
        var r = r
        r.origin = Self.pinnedOrigin(size: r.size, notch: model.notch)
        super.setFrame(r, display: display)
    }

    /// AppKit would otherwise push the panel down, out of the menu bar.
    override func constrainFrameRect(_ r: NSRect, to screen: NSScreen?) -> NSRect { r }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func setFrameOrigin(_ p: NSPoint) { setFrame(NSRect(origin: p, size: frame.size), display: true) }

    /// Put the panel at its pinned place (also done on every resize).
    func pin() { setFrame(frame, display: true) }
}
