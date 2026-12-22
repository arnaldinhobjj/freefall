import AppKit
import Carbon
import Combine
import FreefallClient
import FreefallCore
import SwiftUI

// Freefall lives in the notch, with no Dock icon and no menu bar item.
// Clicking the notch opens the session bar out of it, where you type or
// talk, see what it is doing now and stop it.
// Esc twice stops everything. Settings, History and onboarding are ordinary
// windows, opened from the bar's ··· menu.
//
//   Freefall.app                      normal launch
//   FreefallApp --shot bar|popover|onboarding|settings|history [--theme light|dark] [--frame-file PATH]
//                                     render one window with sample data for screenshots
//                                     (no brain connection, no microphone, no prompts)

final class AppDelegate: NSObject, NSApplicationDelegate {
    let state = AppState.shared
    var windows: [String: NSWindow] = [:]
    var bar: SessionPanel?
    let barModel = SessionBarModel()
    var hotkey: Hotkey?
    var sessionHotkey: Hotkey?
    private var indicatorObserver: AnyCancellable?
    private var taskObserver: AnyCancellable?
    private var activationObserver: NSObjectProtocol?
    private var resignObserver: NSObjectProtocol?
    private var foldObserver: AnyCancellable?
    private var disclosureObserver: NSObjectProtocol?
    /// The app that was in front before Freefall's window, so a task asked for
    /// from the window can hand the keyboard back to it.
    private var lastOtherApp: NSRunningApplication?

    /// The app's menus. The Edit menu's key equivalents are also how AppKit sends
    /// Cmd+V, Cmd+C, Cmd+A and Cmd+Z to the focused field.
    func installMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Freefall", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        if let update = Updater.shared.menuItem() { appMenu.addItem(update) }
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Settings…", action: #selector(openSettings), keyEquivalent: ",").target = self
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide Freefall", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let others = appMenu.addItem(withTitle: "Hide Others", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        others.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Freefall", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)
        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)
        let windowItem = NSMenuItem()
        let window = NSMenu(title: "Window")
        window.addItem(withTitle: "Freefall Bar", action: #selector(openMain), keyEquivalent: "0").target = self
        window.addItem(withTitle: "History", action: #selector(openHistory), keyEquivalent: "y").target = self
        window.addItem(.separator())
        window.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        window.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = window
        main.addItem(windowItem)
        NSApp.windowsMenu = window
        NSApp.mainMenu = main
    }

    @objc func openMain() { showBar() }
    @objc func openSettings() { show("settings") }
    @objc func openHistory() { show("history") }

    func applicationDidFinishLaunching(_ n: Notification) {
        installMenu()
        Updater.shared.start()
        state.overlay.model.visible = state.showBuddy
        state.overlay.model.followPointer = state.followCursor
        state.overlay.show()
        indicatorObserver = state.$status.combineLatest(state.$live, state.$captureMode, state.$privateApp)
            .combineLatest(state.$label, state.$listening)
            .sink { [weak self] _ in
                // Published emits before the properties are set.
                DispatchQueue.main.async { self?.refreshIndicator() }
            }
        if let f = NSWorkspace.shared.frontmostApplication, f.processIdentifier != ProcessInfo.processInfo.processIdentifier {
            lastOtherApp = f
        }
        activationObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { [weak self] n in
            guard let a = n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  a.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return }
            self?.lastOtherApp = a
        }
        // A task started from the bar must not type or click into Freefall: give
        // the front and the keyboard back to the app the user was in. The bar
        // floats, so it stays visible.
        taskObserver = state.$tasks.map { tasks in tasks.first { t in t.state == "active" }?.id }.removeDuplicates().dropFirst().sink { [weak self] id in
            guard id != nil, NSApp.isActive || self?.bar?.isKeyWindow == true, let other = self?.lastOtherApp, !other.isTerminated else { return }
            DispatchQueue.main.async { other.activate() }
        }
        state.showDisclosure = { [weak self] in
            guard let self, self.windows["onboarding"]?.isVisible != true else { return }
            self.show("disclosure")
        }

        hotkey = Hotkey(keyCode: UInt32(kVK_Space), modifiers: UInt32(controlKey),
                        down: { [weak self] in self?.state.startListening() },
                        up: { [weak self] in self?.state.stopListening() })
        // ⌃⌥Space starts a session, and ends it when one is on (Esc twice too).
        sessionHotkey = Hotkey(keyCode: UInt32(kVK_Space), modifiers: UInt32(controlKey | optionKey), id: 2,
                               down: { [weak self] in self?.toggleSession() }, up: {})
        state.sessionEnded = { [weak self] in self?.barModel.collapsed = true }  // back into the notch
        if !state.onboarded { show("onboarding") } else { showBar(focus: false); state.connect() }
    }

    /// Opening Freefall.app again (Finder, Spotlight) opens the bar out of the notch.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if state.onboarded { showBar() } else { show("onboarding") }
        return true
    }

    /// ⌃⌥Space: start a session (just the notch when Live comes on, the bar
    /// otherwise), or stop and exit the one that is on.
    func toggleSession() {
        guard state.onboarded else { return }
        if state.inSession {
            state.endSession()
        } else {
            let live = state.startSession()
            showBar(focus: !live)
        }
    }

    /// Hiding the bar or closing a window keeps Freefall running: the talk shortcut and Live keep working.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationWillTerminate(_ n: Notification) {
        state.session?.close()
        state.brain.stop()  // only stops a brain this app started
    }

    /// The cloud's colour follows the label on its own; what goes where
    /// ("Screen → OpenAI") is on the bar, and in the notch's tooltip.
    func refreshIndicator() {
        bar?.setAccessibilityHelp(state.status == .connected ? state.sendingText : "Not sending anything")
    }

    /// Show Freefall in the notch. `focus` opens the bar with the cursor in its
    /// field; otherwise it shows just the notch without taking the keyboard
    /// from the app in front.
    func showBar(focus: Bool = true) {
        if bar == nil {
            barModel.collapsed = !focus
            let host = NSHostingController(rootView: SessionBar(
                state: state, model: barModel, endSession: { [weak self] in self?.state.endSession() },
                openSettings: { [weak self] in self?.show("settings") },
                openHistory: { [weak self] in self?.show("history") }, hide: { [weak self] in self?.barModel.collapsed = true }))
            let panel = SessionPanel(content: host, model: barModel)
            panel.pin()
            bar = panel
            // Clicking anywhere else folds the bar back into the notch.
            resignObserver = NotificationCenter.default.addObserver(
                forName: NSWindow.didResignKeyNotification, object: panel, queue: .main) { [weak self] _ in
                self?.barModel.collapsed = true
            }
            // Not deduplicated: Stop on the folded bar folds it again.
            foldObserver = barModel.$collapsed.sink { [weak self] folded in
                if folded { DispatchQueue.main.async { self?.releaseKeyboard() } }
            }
        }
        if focus {
            barModel.collapsed = false
            bar?.makeKeyAndOrderFront(nil)
        } else {
            bar?.orderFrontRegardless()
        }
    }

    /// Folded with Esc, × or Stop, the panel would stay the key window and
    /// swallow what is typed next: give the keyboard back to the app in front.
    func releaseKeyboard() {
        guard let bar, barModel.collapsed, bar.isKeyWindow else { return }
        bar.orderOut(nil)  // the only way to give up the key window without activating another app
        bar.orderFrontRegardless()
        // Freefall itself may be in front, after one of its windows was used.
        if NSApp.isActive, !windows.values.contains(where: { $0.isVisible }), let other = lastOtherApp, !other.isTerminated {
            other.activate()
        }
    }

    func show(_ name: String) {
        if let w = windows[name] {
            w.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let w = AppWindows.make(name, state: state) { [weak self] in
            self?.windows[name]?.close()
            if name == "onboarding" {
                self?.state.cancelDemo()  // Skip while the dry run is going
                self?.showBar()
            }
            if name != "disclosure" { self?.state.connect() }  // accepting connects by itself
        }
        w.isReleasedWhenClosed = false
        w.center()
        windows[name] = w
        if name == "disclosure" {
            disclosureObserver = NotificationCenter.default.addObserver(
                forName: NSWindow.willCloseNotification, object: w, queue: .main) { [weak self] _ in
                self?.state.declineDisclosure()
            }
        }
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}

enum AppWindows {
    static func make(_ name: String, state: AppState, onboardingDone: @escaping () -> Void = {}) -> NSWindow {
        let view: AnyView
        var style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable]
        var title = "Freefall"
        switch name {
        case "onboarding":
            view = AnyView(OnboardingView(state: state, finish: onboardingDone))
            style.insert(.fullSizeContentView)
        case "settings":
            view = AnyView(SettingsView(state: state))
            title = "Settings"
            style.insert(.fullSizeContentView)
        case "history":
            view = AnyView(HistoryView(state: state))
            title = "History"
            style.insert(.fullSizeContentView)
        case "disclosure":
            view = AnyView(DisclosureView(state: state, done: onboardingDone))
            title = "What Freefall sends"
        default:
            view = AnyView(PopoverView(state: state).background(.regularMaterial))
        }
        let host = NSHostingController(rootView: view)
        let w = NSWindow(contentViewController: host)
        w.styleMask = style
        w.title = title
        if name == "onboarding" {
            w.titlebarAppearsTransparent = true
            w.titleVisibility = .hidden
        }
        if name == "settings" || name == "history" {
            // Quiet chrome like the mock: no visible title, content runs under the bar.
            w.titleVisibility = .hidden
            w.titlebarAppearsTransparent = true
        }
        return w
    }
}

/// Global hotkey with press and release (push to talk), via Carbon.
final class Hotkey {
    var ref: EventHotKeyRef?
    var handler: EventHandlerRef?
    let down: () -> Void
    let up: () -> Void

    let id: UInt32

    /// `id` tells this key from the app's other hotkeys: every handler sees every hotkey event.
    init(keyCode: UInt32, modifiers: UInt32, id: UInt32 = 1, down: @escaping () -> Void, up: @escaping () -> Void) {
        self.id = id
        self.down = down
        self.up = up
        var types = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
                     EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
        let me = Unmanaged.passUnretained(self).toOpaque()
        InstallEventHandler(GetApplicationEventTarget(), { _, event, data in
            guard let data, let event else { return noErr }
            let hk = Unmanaged<Hotkey>.fromOpaque(data).takeUnretainedValue()
            var hit = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &hit)
            guard hit.id == hk.id else { return OSStatus(eventNotHandledErr) }
            if GetEventKind(event) == UInt32(kEventHotKeyPressed) { hk.down() } else { hk.up() }
            return noErr
        }, 2, &types, me, &handler)
        RegisterEventHotKey(keyCode, modifiers, EventHotKeyID(signature: OSType(0x4646_4C4C), id: id), GetApplicationEventTarget(), 0, &ref)
    }

    deinit {
        if let ref { UnregisterEventHotKey(ref) }
        if let handler { RemoveEventHandler(handler) }
    }
}

// MARK: - Entry

let argv = CommandLine.arguments
// --permissions FILE: what macOS grants this app (a terminal's doctor sees the terminal's grants). Prompts for nothing.
if let i = argv.firstIndex(of: "--permissions"), i + 1 < argv.count {
    let mic = MicStreamer.permission
    let rows = ["Screen Recording": CGPreflightScreenCaptureAccess(), "Accessibility": AXPermission.trusted,
                "Post events": CGPreflightPostEventAccess(), "Input Monitoring": CGPreflightListenEventAccess(),
                "Microphone": mic == .authorized]
    let text = rows.sorted { $0.key < $1.key }.map { "\($0.key): \($0.value ? "granted" : "missing")" }
        + ["Microphone status code: \(mic.rawValue)", "App: \(Bundle.main.bundlePath)"]
    do { try text.joined(separator: "\n").write(toFile: argv[i + 1], atomically: true, encoding: .utf8) } catch { exit(1) }
    exit(0)
}
let app = NSApplication.shared
if let i = argv.firstIndex(of: "--shot"), i + 1 < argv.count {
    Shots.run(name: argv[i + 1], argv: argv)
} else {
    let delegate = AppDelegate()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)  // no Dock icon, no menu bar item: just the notch
    withExtendedLifetime(delegate) { app.run() }
}
