import FreefallClient
import FreefallCore
import SwiftUI

/// Settings: 700 x 520, sidebar + grouped forms.
struct SettingsView: View {
    enum Pane: String, CaseIterable, Identifiable {
        case general = "General", voice = "Voice", models = "Models", safety = "Safety", shortcuts = "Shortcuts", privacy = "Privacy", about = "About"
        var id: String { rawValue }
        var icon: (String, Color) {
            switch self {
            case .general: return ("gearshape.fill", .gray)
            case .voice: return ("mic.fill", P.canopy)
            case .models: return ("cpu", P.sky)
            case .safety: return ("shield.fill", P.hold)
            case .shortcuts: return ("command", .gray)
            case .privacy: return ("lock.fill", P.landed)
            case .about: return ("info", .gray)
            }
        }
    }

    @ObservedObject var state: AppState
    @State var pane: Pane? = .general
    @State var launchAtLogin = LoginItem.isOn
    @State var loginItemFailed = false
    @AppStorage(PointerSpeed.defaultsKey) var pointerSpeed = PointerSpeed.normal.rawValue
    @StateObject var mic = MicrophonePermission()

    var body: some View {
        NavigationSplitView {
            List(Pane.allCases, selection: $pane) { p in
                Label {
                    Text(p.rawValue).font(T.body)
                } icon: {
                    Image(systemName: p.icon.0).font(.system(size: 10, weight: .semibold)).foregroundStyle(.white)
                        .frame(width: 20, height: 20)
                        .background(RoundedRectangle(cornerRadius: 5).fill(p.icon.1.opacity(0.85)))
                }
                .tag(p)
            }
            .navigationSplitViewColumnWidth(170)
        } detail: {
            Group {
                switch pane ?? .general {
                case .general: general
                case .models: models
                case .safety: safety
                case .privacy: privacy
                case .shortcuts: shortcuts
                case .voice: voice
                case .about: about
                }
            }
            .formStyle(.grouped)
            .toggleStyle(CanopySwitch())
            .safeAreaInset(edge: .top, spacing: 0) {
                Text((pane ?? .general).rawValue).font(T.title).foregroundStyle(P.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 20).padding(.top, 14)
            }
        }
        .tint(P.canopy)
        .frame(width: 700, height: 520)
    }

    var general: some View {
        Form {
            Section(header: FormHeader("Behaviour")) {
                LabeledContent("Input mode") {
                    ModeSegments(mode: $state.mode, driveAllowed: state.driveConsent).frame(width: 320)
                }
                Toggle(isOn: $state.careful) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Careful")
                        Text("Waits for the screen to settle after every step (2 seconds at most). Off: goes on at once.").font(T.callout).foregroundStyle(P.ink2)
                    }
                }
                VStack(alignment: .leading, spacing: 2) {
                    Picker("Pointer speed", selection: $pointerSpeed) {
                        ForEach(PointerSpeed.allCases) { Text($0.label).tag($0.rawValue) }
                    }
                    Text((PointerSpeed(rawValue: pointerSpeed) ?? .normal).help)
                        .font(T.callout).foregroundStyle(P.ink2)
                }
                Toggle("Show the buddy", isOn: $state.showBuddy)
                Toggle("Follow my cursor when idle", isOn: $state.followCursor)
                Toggle("Open Freefall at login", isOn: Binding(
                    get: { launchAtLogin },
                    set: { on in
                        loginItemFailed = !LoginItem.set(on)
                        launchAtLogin = LoginItem.isOn
                    }))
                if loginItemFailed {
                    Text("macOS did not allow it. Move Freefall to Applications and try again.")
                        .font(T.callout).foregroundStyle(P.cutaway)
                } else if LoginItem.needsApproval {
                    Text("Approve Freefall in System Settings > General > Login Items.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            InstructionsSection(zeroRetention: state.zeroRetention)
            safetySection
            brainSection
        }
    }

    var safetySection: some View {
        Section(header: FormHeader("Safety")) {
            VStack(alignment: .leading, spacing: 4) {
                Picker("Permissions", selection: $state.permissions) {
                    ForEach(PermissionMode.allCases, id: \.self) { Text($0.title).tag($0) }
                }
                .pickerStyle(.segmented)
                Text(state.permissions.note).font(T.callout).foregroundStyle(P.ink2)
            }
            Toggle(isOn: $state.confirmRisky) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Ask before sending, deleting, paying or entering a password")
                    Text("Everything else runs without asking. Off: Freefall never asks. Full access asks only about paying and deleting what it did not create.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            .disabled(state.permissions == .fullAccess)
            Stepper(value: $state.countdown, in: 1...10) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack { Text("Countdown"); Spacer(); Text("\(state.countdown) s").font(T.mono.monospacedDigit()).foregroundStyle(P.ink2) }
                    Text("With Full access: the pause before Freefall sends a message or deletes something it made, so you can stop it. Takes effect the next time the brain starts.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Toggle(isOn: $state.driveConsent) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Allow Drive mode")
                    Text("Drive uses your real mouse and keyboard. Press Esc twice to stop.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            LabeledContent("Stop") { Text("Esc twice, always on").foregroundStyle(P.ink2) }
            VStack(alignment: .leading, spacing: 4) {
                Picker("Pointer tolerance", selection: $state.pointerTolerance) {
                    ForEach(PointerTolerance.allCases, id: \.self) { Text($0.title).tag($0) }
                }
                .pickerStyle(.segmented)
                Text(state.pointerTolerance.note + " Used in Drive and Dry-run.").font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    var brainSection: some View {
        Section(header: FormHeader("Brain")) {
            LabeledContent("Brain") {
                HStack(spacing: 8) {
                    statusDot
                    TextField("", text: $state.brainURL).font(T.mono).textFieldStyle(.roundedBorder).frame(width: 230)
                    if case .unreachable = state.status { Button("Retry") { state.connect() } }
                }
            }
            if let note = state.brainNote {
                Text(note).font(T.callout).foregroundStyle(P.ink2).textSelection(.enabled)
            }
            Toggle(isOn: $state.autoStartBrain) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Start the brain automatically")
                    Text("Freefall starts its own brain with your model and keys, and connects only to that brain. Turn off to use a brain you started yourself.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            LabeledContent("Provider and model") {
                HStack {
                    Picker("", selection: Binding(get: { state.provider }, set: { name in
                        state.provider = name
                        state.model = BrainLaunch.provider(named: name).defaultModel
                        state.brainSettingsChanged()
                    })) {
                        ForEach(BrainLaunch.providers, id: \.name) { Text($0.name).tag($0.name) }
                    }.labelsHidden().frame(width: 110)
                    TextField("", text: $state.model).font(T.mono).textFieldStyle(.roundedBorder).frame(width: 130)
                        .onSubmit { state.brainSettingsChanged() }
                }
            }
            ChatGPTPlanRow(state: state)
        }
    }

    var statusDot: some View {
        let (text, color): (String, Color) = {
            switch state.status {
            case .connected: return ("Connected", P.landed)
            case .connecting: return ("Connecting", P.hold)
            case .unreachable: return ("Not reachable", P.cutaway)
            case .off: return ("Not connected", P.ink3)
            }
        }()
        return HStack(spacing: 5) {
            Circle().fill(color).frame(width: 6, height: 6)
            Text(text).font(T.caption).foregroundStyle(P.ink2)
        }
    }

    @State var keyDraft = KeychainDraft()
    @State var keyAccount = "OPENAI_API_KEY"

    var models: some View {
        Form {
            brainSection
            Section(header: FormHeader("API keys")) {
                Picker("Key", selection: $keyAccount) {
                    ForEach(BrainLaunch.keyAccounts, id: \.self) { Text($0).font(T.mono) }
                }
                .onChange(of: keyAccount) { _, _ in
                    keyDraft = KeychainDraft()
                }
                if KeychainStore.has(account: keyAccount) && !keyDraft.replacing {
                    LabeledContent("Saved in Keychain") {
                        Button("Replace") { keyDraft.beginReplacement() }
                    }
                } else {
                    HStack {
                        SecureField("Paste the key", text: $keyDraft.value)
                        Button("Save") {
                            if keyDraft.save(using: { KeychainStore.save($0, account: keyAccount) }) {
                                state.brainSettingsChanged()
                            }
                        }.disabled(!keyDraft.canSave)
                    }
                }
                if keyDraft.saveFailed { Text("Could not save to Keychain. Try again.").foregroundStyle(.red) }
                Text("Keys stay in your login Keychain. Freefall hands the selected model's key (and the OpenAI key, for voice) only to the brain it starts on this Mac, as that process's environment: never over the network, never to files or logs. Saving a key or changing the model restarts that brain. A brain you start yourself, or a remote one, uses its own environment.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    var safety: some View { Form { safetySection } }

    var privacy: some View {
        Form {
            Section(header: FormHeader("What leaves your Mac")) {
                Picker("Share", selection: $state.captureMode) {
                    Text("Whole screen").tag(CaptureMode.screen)
                    Text("Private mode: one app").tag(CaptureMode.app)
                }
                if state.captureMode == .app {
                    Picker("App to share", selection: $state.privateApp) {
                        Text("Pick an app").tag("")
                        ForEach(Self.appChoices(state.privateApp), id: \.self) { Text($0).tag($0) }
                    }
                }
                Text(state.sendingText + ".").font(T.callout).foregroundStyle(P.ink2)
                Text(state.captureMode == .screen
                     ? "Every window on the display you are using streams to the model while Freefall runs, plus your voice and the text of the app you are using."
                     : "Only that app's windows are sent; everything else is blacked out, and Freefall reads and acts in that app only.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            Section(header: FormHeader("What stays on your Mac")) {
                Toggle("Zero retention", isOn: $state.zeroRetention)
                Text("On: Freefall keeps no history and writes none of your requests, transcripts or typed text to disk. Takes effect for the brain the next time it starts.")
                    .font(T.callout).foregroundStyle(P.ink2)
                Toggle("Learn from my tasks", isOn: $state.learnFromTasks)
                    .disabled(state.zeroRetention)
                Text("Freefall remembers which steps worked in which app, never what you typed, and uses that to do better next time. It stays on this Mac. Off under zero retention. Takes effect the next time the brain starts.")
                    .font(T.callout).foregroundStyle(P.ink2)
                Button("Forget what Freefall learned") { Self.forgetLearning() }
            }
            Section(header: FormHeader("What the model sees")) {
                Toggle("Let the model see Freefall", isOn: $state.letModelSeeFreefall)
                Text("Off: the buddy, pills and the Freefall bar are hidden from screen capture.").font(T.callout).foregroundStyle(P.ink2)
            }
            Section(header: FormHeader("Permissions")) {
                permissionRow("Screen Recording", CGPreflightScreenCaptureAccess()) {
                    PermissionsModel.open("Privacy_ScreenCapture")
                }
                if !CGPreflightScreenCaptureAccess() {
                    Text("If Freefall is already listed and switched on, remove it with − and add it again: macOS ties the permission to one build of the app.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
                permissionRow("Accessibility", AXIsProcessTrusted()) {
                    PermissionsModel.open("Privacy_Accessibility")
                }
                permissionRow("Microphone", mic.status == .authorized,
                              button: mic.status == .notDetermined ? "Allow" : "Open") {
                    Task { await mic.resolve { PermissionsModel.open("Privacy_Microphone") } }
                }
                .disabled(mic.requesting)
                .onAppear { mic.refresh() }
                .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                    mic.refresh()
                }
            }
        }
    }

    /// Deletes what the brain learned from earlier tasks (learn.py:
    /// ~/.freefall/learning). Same as `freefall learn --reset`.
    static func forgetLearning() {
        let dir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".freefall/learning", isDirectory: true)
        try? FileManager.default.removeItem(at: dir)
    }

    /// Running apps for the Private mode picker, keeping the saved one listed.
    static func appChoices(_ saved: String) -> [String] {
        var apps = AppState.shareableApps()
        if !saved.isEmpty, !apps.contains(saved) { apps.insert(saved, at: 0) }
        return apps
    }

    func permissionRow(_ name: String, _ ok: Bool, button: String = "Open", action: @escaping () -> Void) -> some View {
        LabeledContent(name) {
            HStack {
                Image(systemName: ok ? "checkmark.circle.fill" : "circle").foregroundStyle(ok ? P.landed : P.ink3)
                Button(button, action: action)
            }
        }
    }

    var shortcuts: some View {
        Form {
            Section(header: FormHeader("Keys")) {
                LabeledContent("Push to talk") { Keycap(text: Freefall.talkShortcut) }
                LabeledContent("Start or stop Freefall") { Keycap(text: "⌃⌥Space") }
                LabeledContent("Stop and exit") { Keycap(text: "Esc Esc") }
                LabeledContent("Confirm / cancel") { Text("Click Now or Cancel on the card").foregroundStyle(P.ink2) }
            }
        }
    }

    var voice: some View {
        Form {
            Section(header: FormHeader("Voice")) {
                LabeledContent("Microphone") { Text("System default").foregroundStyle(P.ink2) }
                LabeledContent("Format") { Text("24 kHz mono, 40 ms chunks").font(T.mono).foregroundStyle(P.ink2) }
                Text("The microphone opens while you hold the talk keys, and stays open while Live is on.").font(T.callout).foregroundStyle(P.ink2)
                Picker("Live model", selection: Binding(get: { LiveProviders.forApp(state.liveProvider) }, set: { spec in
                    state.defaults.set(true, forKey: AppState.livePickedKey)
                    let wasLive = state.live
                    if wasLive { state.setLive(false) }
                    state.liveProvider = spec
                    if wasLive { state.setLive(true) }
                })) {
                    ForEach(LiveProviders.choices, id: \.spec) { c in Text(c.name).tag(c.spec) }
                }
                Text(LiveProviders.isLocal(state.liveProvider)
                     ? "Hands free on this Mac: it listens all the time, works out whether you are talking to it or to someone else, and acts only on what is meant for it. Uses your speech-to-text and planner models; no key."
                     : "Streams your voice and screen to the live model while Live is on. Needs its key.").font(T.callout).foregroundStyle(P.ink2)
                Toggle("Start in Live mode", isOn: $state.liveByDefault)
                Text("Once you have turned Live on yourself, Freefall starts listening right away at launch instead of waiting for the talk keys (a cloud live model also needs its key saved).").font(T.callout).foregroundStyle(P.ink2)
            }
            Section(header: FormHeader("Spoken replies")) {
                Toggle("Speak replies", isOn: $state.voiceOn)
                Picker("Voice engine", selection: $state.voiceEngine) {
                    Text("On this Mac").tag(SpeechSettings.Engine.system)
                    Text("OpenAI (cloud)").tag(SpeechSettings.Engine.openai)
                }
                .disabled(!state.voiceOn)
                .onChange(of: state.voiceEngine) { _, _ in state.voiceName = "" }
                Picker("Voice", selection: $state.voiceName) {
                    Text("Default").tag("")
                    if state.voiceEngine == .system {
                        ForEach(SystemSpeech.voices, id: \.id) { v in Text(v.name).tag(v.id) }
                    } else {
                        ForEach(SpeechSettings.cloudVoices, id: \.self) { Text($0.capitalized).tag($0) }
                    }
                }
                .disabled(!state.voiceOn)
                HStack {
                    Text("Rate")
                    Spacer()
                    Text("Slow").font(T.caption).foregroundStyle(P.ink3)
                    Slider(value: $state.voiceRate, in: 0...1).frame(width: 150)
                    Text("Fast").font(T.caption).foregroundStyle(P.ink3)
                }
                .disabled(!state.voiceOn)
                Text(state.voiceEngine == .system
                     ? "Spoken on this Mac: no key, nothing leaves your computer. The talk keys or Esc stop it at once."
                     : (KeychainStore.has(account: "OPENAI_API_KEY")
                        ? "Each reply's text goes to OpenAI with your OpenAI key and plays as it streams. The talk keys or Esc stop it at once."
                        : "Needs an OpenAI key (Settings > Models). Until then replies are spoken on this Mac."))
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    var about: some View {
        Form {
            Section {
                HStack(spacing: 12) {
                    DropMark(size: 36)
                    VStack(alignment: .leading) {
                        Text("Freefall").font(T.title)
                        Text("Version \(Freefall.version). Open source, model-agnostic.").font(T.callout).foregroundStyle(P.ink2)
                    }
                }
            }
        }
    }
}

/// Custom instructions: the same list as "remember that..." by voice.
struct InstructionsSection: View {
    let zeroRetention: Bool
    @State private var draft = ""
    @State private var opened: [String] = []
    @State private var note = ""

    private var edited: [String] { InstructionsFile.lines(in: draft) }

    var body: some View {
        Section(header: FormHeader("Custom instructions")) {
            VStack(alignment: .leading, spacing: 6) {
                TextEditor(text: $draft)
                    .font(T.body)
                    .frame(height: 90)
                    .accessibilityLabel("Custom instructions")
                Text("One per line, for example: Prefer Apple Mail over Gmail. Freefall follows them in every task. You can also say \u{201C}remember that\u{2026}\u{201D}.")
                    .font(T.callout).foregroundStyle(P.ink2)
                HStack {
                    Text(zeroRetention ? "Zero retention is on, so nothing is saved." : note)
                        .font(T.callout).foregroundStyle(P.ink2)
                    Spacer()
                    Button("Save") { save() }.disabled(zeroRetention || edited == opened)
                }
            }
        }
        .onAppear { if edited == opened { reload() } }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            if edited == opened { reload() }  // never over unsaved edits
        }
    }

    private func reload() {
        do { opened = try InstructionsFile.load() } catch {
            note = "Could not read ~/.freefall/instructions.md."
            return
        }
        draft = opened.joined(separator: "\n")
    }

    private func save() {
        do {
            let next = InstructionsFile.merged(edited: edited, opened: opened, onDisk: try InstructionsFile.load())
            guard InstructionsFile.fits(next) else {
                note = "Not saved: at most \(InstructionsFile.maxLines) lines of \(InstructionsFile.maxChars) characters."
                return
            }
            try InstructionsFile.save(next)
            reload()
            note = "Saved."
        } catch {
            note = "Could not save. Try again."
        }
    }
}
