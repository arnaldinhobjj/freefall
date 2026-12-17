import AppKit
import CoreGraphics
import FreefallClient
import FreefallCore
import SwiftUI

/// The floating bar Freefall opens from the Dock (or ⌃Space): type or talk,
/// see what it is doing right now in plain words, stop it. It floats over every
/// app near the bottom of the screen; the Drop and its pill show the rest on
/// screen. Settings and History are in the menus and the bar's ··· menu.
struct SessionBar: View {
    @ObservedObject var state: AppState
    var openSettings: () -> Void = {}
    var openHistory: () -> Void = {}
    var hide: () -> Void = {}
    @FocusState var askFocused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            topRow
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
            if let note = state.brainNote, state.status != .connected {
                Text(note).font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
            if state.live && !CGPreflightScreenCaptureAccess() {
                Text("Screen Recording is off. If Freefall is already listed in Settings, remove it with − and add it again.")
                    .font(T.caption).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(14)
        .frame(width: 520)
        .background(
            RoundedRectangle(cornerRadius: 18, style: .continuous)
                .fill(.regularMaterial)
                .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).fill(P.materialTint.opacity(0.5)))
        )
        .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(P.hairlineStrong, lineWidth: 0.5))
        .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
        .animation(Theme.Motion.soft, value: nowLine?.text)
        .onExitCommand(perform: hide)  // Esc in the bar hides it; Esc twice anywhere still stops everything
        .onAppear { askFocused = true }
    }

    // MARK: - Rows

    var topRow: some View {
        HStack(spacing: 8) {
            DropMark(size: 16)
            HStack(spacing: 5) {
                Circle().fill(statusText.1).frame(width: 6, height: 6)
                Text(statusText.0).font(T.label).foregroundStyle(P.ink)
            }
            .accessibilityElement(children: .combine)
            if state.status == .connected {
                Text(state.menuBarTitle).font(T.caption).foregroundStyle(P.ink3).lineLimit(1)
                    .help(state.sendingText)
            }
            Spacer(minLength: 8)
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
            Button(action: hide) {
                Image(systemName: "xmark").font(.system(size: 10, weight: .bold)).foregroundStyle(P.ink3)
                    .frame(width: 18, height: 18)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Hide")
            .help("Hide (Esc). Freefall keeps running: hold \(Freefall.talkShortcut) to talk.")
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
            TextField(state.live ? "Talk, or type what to do" : "Ask Freefall to do something", text: $state.draft)
                .textFieldStyle(.plain)
                .font(.system(size: 15))
                .foregroundStyle(P.ink)
                .focused($askFocused)
                .onSubmit { state.ask(state.draft) }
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
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(P.surfaceSunken.opacity(0.8)))
    }

    // MARK: - Words

    var statusText: (String, Color) {
        switch state.status {
        case .off: return ("Not connected", P.ink3)
        case .connecting: return ("Connecting", P.hold)
        case .unreachable: return ("Not reachable", P.cutaway)
        case .connected:
            let s = state.menuBarActivity.displayLabel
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

/// A floating panel that takes typing without making Freefall the front app,
/// so the app you work in stays in front and keeps the keyboard for tasks.
final class SessionPanel: NSPanel {
    /// `content` resizes the panel to fit (preferredContentSize); the bottom
    /// edge stays put, so a taller bar grows upward.
    init(content: NSHostingController<some View>) {
        content.sizingOptions = [.preferredContentSize]
        super.init(contentRect: NSRect(origin: .zero, size: content.view.fittingSize),
                   styleMask: [.nonactivatingPanel, .borderless, .fullSizeContentView],
                   backing: .buffered, defer: false)
        isFloatingPanel = true
        level = .floating
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        isMovableByWindowBackground = true
        hidesOnDeactivate = false
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        contentViewController = content
        setFrameAutosaveName("FreefallSessionBar")
    }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    /// Bottom centre of the screen with the pointer, above the Dock, the first time.
    func placeIfNew() {
        guard !setFrameUsingName("FreefallSessionBar") else { return }
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { $0.frame.contains(mouse) } ?? NSScreen.main
        guard let area = screen?.visibleFrame else { return }
        setFrameOrigin(NSPoint(x: area.midX - frame.width / 2, y: area.minY + 24))
    }
}
