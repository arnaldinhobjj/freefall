import AppKit
import AVFoundation
import Combine
import FreefallClient
import FreefallCore
import Security

/// One executed line and its six clocks (ms), for the popover and History.
struct Step: Identifiable, Codable, Equatable {
    enum Status: String, Codable { case done, active, waiting, todo, failed }
    var id: String  // cmd_id
    var line: String
    var text: String  // plain words: "Typed \"Jev\""
    var status: Status
    var ok = true
    var via = ""
    var see: Double?, send: Double?, think: Double?, act: Double?, app: Double?, check: Double?
    var waitedMs: Double?  // confirmation wait inside Act
    var totalMs: Double { [see, send, think, act, app, check].compactMap { $0 }.reduce(0, +) }
}

struct TaskRecord: Identifiable, Codable, Equatable {
    /// A UUID the app assigns when it first sees the task. Older history.json
    /// records kept the brain's task id here; they still load.
    var id: String
    /// "<brain session>/<task id>": the brain numbers tasks from 1 in every
    /// session, so the raw task id is not unique. Nil in older records.
    var run: String?
    var title: String
    var state: String  // active | queued | done | stopped
    var started: Date
    var ended: Date?
    var mode: String
    var notes: [String] = []
    var steps: [Step] = []
    var duration: Double { (ended ?? Date()).timeIntervalSince(started) }
    var landed: Bool { state == "done" }
}

/// History bookkeeping: brain events land on the record of their own run.
enum TaskBook {
    static func run(session: String?, task: String) -> String { "\(session ?? "")/\(task)" }

    /// Applies a task update; a task first seen gets a new record (fresh
    /// UUID, start time and mode) even when an older run had the same task id.
    static func update(_ t: TaskUpdated, session: String?, mode: String, in tasks: inout [TaskRecord], now: Date = Date()) {
        let key = run(session: session, task: t.task_id)
        if let i = tasks.firstIndex(where: { $0.run == key }) {
            tasks[i].state = t.state
            tasks[i].title = t.title
            if let n = t.notes { tasks[i].notes = n }
            if t.state == "done" || t.state == "stopped" { tasks[i].ended = tasks[i].ended ?? now }
        } else {
            let ended: Date? = t.state == "done" || t.state == "stopped" ? now : nil
            tasks.insert(TaskRecord(id: UUID().uuidString, run: key, title: t.title, state: t.state, started: now, ended: ended,
                                    mode: mode, notes: t.notes ?? []), at: 0)
        }
    }

    /// Ends tasks whose session is gone (closed, crashed, or saved by an
    /// earlier run): the brain's last update for them never comes, and an
    /// "active" record would keep Freefall in a session forever. Returns
    /// whether anything changed. `at` nil: the end is unknown (loaded from
    /// disk), so the task ends when it started.
    @discardableResult
    static func endOrphans(in tasks: inout [TaskRecord], at now: Date?) -> Bool {
        var changed = false
        for i in tasks.indices where tasks[i].state == "active" || tasks[i].state == "queued" {
            tasks[i].state = "stopped"
            tasks[i].ended = tasks[i].ended ?? now ?? tasks[i].started
            changed = true
        }
        return changed
    }

    /// The active task of this session (never a stale record from history).
    static func activeIndex(session: String?, in tasks: [TaskRecord]) -> Int? {
        let prefix = run(session: session, task: "")
        return tasks.firstIndex { $0.state == "active" && ($0.run?.hasPrefix(prefix) ?? false) }
    }

    /// Records a finished command as a step of the active task, matching
    /// command ids within that record only.
    static func record(_ step: Step, session: String?, in tasks: inout [TaskRecord]) {
        guard let i = activeIndex(session: session, in: tasks) else { return }
        if let j = tasks[i].steps.firstIndex(where: { $0.id == step.id }) { tasks[i].steps[j] = step } else { tasks[i].steps.append(step) }
    }

    /// The step a clock report belongs to: command ids restart with each
    /// brain session, so only this session's records are searched.
    static func stepIndex(cmd: String, session: String?, in tasks: [TaskRecord]) -> (Int, Int)? {
        let prefix = run(session: session, task: "")
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) ?? false {
            if let j = tasks[i].steps.firstIndex(where: { $0.id == cmd }) { return (i, j) }
        }
        return nil
    }
}

/// Push-to-talk audio waiting for the brain: at most 30 s (40 ms chunks).
struct HeldSpeech {
    static let limit = 750
    private(set) var chunks: [Data] = []
    private(set) var ended = false

    mutating func add(_ c: Data) {
        guard !ended, chunks.count < Self.limit else { return }
        chunks.append(c)
    }
    mutating func released() { ended = !chunks.isEmpty }
    mutating func drop() { self = HeldSpeech() }
    mutating func take() -> ([Data], Bool) {
        defer { drop() }
        return (chunks, ended)
    }
}

enum ConnectionStatus: Equatable { case off, connecting, connected, unreachable(String) }

/// The brain uses Listening between tasks even when the client microphone is closed.
struct MenuBarActivity {
    let label: BuddyState
    let microphoneOpen: Bool

    var displayLabel: BuddyState {
        guard label == .idle || label == .listening else { return label }
        return microphoneOpen ? .listening : .idle
    }

    var isActive: Bool {
        microphoneOpen || label == .thinking || label == .working || label == .waiting
    }
}

/// App-wide state. Settings persist in UserDefaults, history in Application
/// Support, API keys in the Keychain (never in files).
final class AppState: ObservableObject {
    static let shared = AppState()

    @Published var mode: InputMode {
        didSet {
            defaults.set(mode.rawValue, forKey: "mode")
            if mode != oldValue, let active = session {
                active.close()
                session = nil
                status = .off
                endOrphans()
                if live || listening { connect() }  // the mic is open: carry on in the new mode
            }
        }
    }
    @Published var brainURL: String { didSet { defaults.set(brainURL, forKey: "brainURL") } }
    @Published var provider: String { didSet { defaults.set(provider, forKey: "provider") } }
    @Published var model: String { didSet { defaults.set(model, forKey: "model") } }
    @Published var driveConsent: Bool { didSet { defaults.set(driveConsent, forKey: "driveConsent"); if !driveConsent && mode == .drive { mode = .background } } }
    /// Ask before sending, deleting, paying or entering credentials (default
    /// on). Off: Freefall never asks. Sent to the brain in session.create.
    @Published var confirmRisky: Bool { didSet { defaults.set(confirmRisky, forKey: "confirmRisky"); captureChanged(oldValue != confirmRisky) } }
    /// Default: read each request back and wait for a yes. Full access:
    /// announce it and act without asking. Sent in session.create.
    @Published var permissions: PermissionMode { didSet { defaults.set(permissions.rawValue, forKey: "permissions"); captureChanged(oldValue != permissions) } }
    /// Seconds between "Sending in 3 seconds" and the send, when Freefall does
    /// not ask first (BrainLaunch.reviewPause, read when the brain starts).
    @Published var countdown: Int { didSet { defaults.set(countdown, forKey: "countdown") } }
    @Published var showBuddy: Bool { didSet { defaults.set(showBuddy, forKey: "showBuddy"); overlay.model.visible = showBuddy } }
    @Published var followCursor: Bool { didSet { defaults.set(followCursor, forKey: "buddyFollowsCursor"); overlay.model.followPointer = followCursor } }
    /// Wait for the screen to settle after every step.
    @Published var careful: Bool {
        didSet {
            defaults.set(careful, forKey: "careful")
            session?.careful = careful
        }
    }
    @Published var letModelSeeFreefall: Bool { didSet { defaults.set(letModelSeeFreefall, forKey: "seeFreefall"); captureChanged(oldValue != letModelSeeFreefall) } }
    /// Zero retention: no history on disk, and the brain writes no prompts
    /// or typed text (FREEFALL_ZERO_RETENTION, read when the brain starts).
    @Published var zeroRetention: Bool {
        didSet {
            defaults.set(zeroRetention, forKey: HistoryStore.zeroRetentionKey)
            if zeroRetention { HistoryStore.erase() }
            // Tasks kept in memory while zero retention was on must not reach
            // disk on the next save after it is turned off.
            else if oldValue { tasks.removeAll() }
        }
    }
    @Published var onboarded: Bool { didSet { defaults.set(onboarded, forKey: "onboarded") } }
    /// Self-improvement: the brain learns from how its own tasks went
    /// (FREEFALL_LEARN, read when the brain starts; off under zero retention).
    @Published var learnFromTasks: Bool { didSet { defaults.set(learnFromTasks, forKey: "learnFromTasks") } }
    /// `screen` (default): the whole display goes to the model. `app`: Private
    /// mode, only `privateApp`'s windows.
    @Published var captureMode: CaptureMode { didSet { defaults.set(captureMode.rawValue, forKey: "captureMode"); captureChanged(oldValue != captureMode) } }
    @Published var privateApp: String { didSet { defaults.set(privateApp, forKey: "privateApp"); captureChanged(oldValue != privateApp && captureMode == .app) } }
    /// The companies the user accepted in the disclosure (what Freefall
    /// sends, and to whom). Stored as a set, so turning Live on or switching
    /// the model to a company not in it asks again before any frame or audio
    /// goes there.
    @Published var consent: Disclosure.Consent {
        didSet { defaults.set(consent.stored, forKey: "disclosureRecipients") }
    }
    /// Live was asked for, but its company is not accepted yet: the
    /// disclosure names it, and accepting turns Live on.
    @Published var wantsLive = false
    /// Who receives data right now (with the Live model while Live is on or asked for).
    var shownRecipients: [String] { recipients(includeLive: live || wantsLive) }
    /// Accepted, and the acceptance covers everyone who would receive data now.
    /// No frame is sent before this (connect() waits for it). Live that is
    /// only asked for does not count: setLive checks its company itself, and
    /// saying no to it must not lock typed requests out.
    var disclosureAccepted: Bool { consent.covers(recipients(includeLive: live)) }
    /// Set when something wanted to connect before the disclosure was accepted.
    @Published var needsDisclosure = false
    /// Shows the disclosure window (set by the app delegate).
    var showDisclosure: () -> Void = {}

    @Published var autoStartBrain: Bool { didSet { defaults.set(autoStartBrain, forKey: "autoStartBrain") } }
    /// How much pointer motion counts as "you took control" in Drive and Dry-run.
    @Published var pointerTolerance: PointerTolerance {
        didSet {
            defaults.set(pointerTolerance.rawValue, forKey: "pointerTolerance")
            if pointerTolerance != oldValue, session != nil { connect() }  // the input tap reads it at session start
        }
    }

    // Spoken replies (Settings > Voice). Applied to the next session.
    @Published var voiceOn: Bool { didSet { defaults.set(voiceOn, forKey: "voiceOn"); speechChanged() } }
    @Published var voiceEngine: SpeechSettings.Engine { didSet { defaults.set(voiceEngine.rawValue, forKey: "voiceEngine"); speechChanged() } }
    @Published var voiceName: String { didSet { defaults.set(voiceName, forKey: "voiceName"); speechChanged() } }
    @Published var voiceRate: Double { didSet { defaults.set(voiceRate, forKey: "voiceRate"); speechChanged() } }

    var speechSettings: SpeechSettings {
        SpeechSettings(enabled: voiceOn, engine: voiceEngine, voice: voiceName.isEmpty ? nil : voiceName, rate: voiceRate)
    }

    /// The running session keeps its engine; swap it for the new settings.
    func speechChanged() {
        session?.setSpeech(speechSettings, key: { KeychainStore.read(account: "OPENAI_API_KEY") })
    }

    @Published var status: ConnectionStatus = .off
    @Published var label: BuddyState = .idle
    @Published var tasks: [TaskRecord] = []
    @Published var draft = ""
    /// What Freefall said last, for the notch bar (kept in memory only).
    @Published var lastReply: String?
    @Published var listening = false
    @Published var live = false
    /// The microphone is muted while Live stays on. Never stored: every
    /// launch starts unmuted.
    @Published var micMuted = false
    @Published var liveDetail: String?
    @Published var liveProvider: String { didSet { defaults.set(liveProvider, forKey: "liveProvider") } }
    /// Start in Live mode when the live model's key is saved and the user
    /// already agreed to send it the screen and voice. On by default; turning
    /// Live off in the popover turns this off too, so it stays off.
    @Published var liveByDefault: Bool { didSet { defaults.set(liveByDefault, forKey: "liveByDefault") } }
    private var liveAutoTried = false
    /// One line about the brain: who runs it, or what went wrong, in plain words.
    @Published var brainNote: String?
    /// "Use my ChatGPT plan": is the user's Codex CLI there and signed in (category only).
    @Published var chatgptSignIn: ChatGPTPlan.SignIn = .unchecked
    /// "Use my Claude plan": is the user's Claude Code there and signed in.
    @Published var claudeSignIn: ClaudePlan.SignIn = .unchecked
    /// The first-run dry run: nil = not run, else what happened.
    @Published var demo: DemoState = .idle

    enum DemoState: Equatable { case idle, running, done(planned: Int, said: String), failed(String) }

    let defaults = UserDefaults.standard
    let overlay = OverlayController()
    let brain = BrainProcess()
    var pendingText: [String] = []
    var forcedMode: InputMode?
    var session: ClientSession?
    let mic = MicStreamer()
    var audioSeq: UInt32 = 0
    var confirmStarted: [String: Date] = [:]
    /// Stops the run and Live when the screen locks or the Mac sleeps.
    let sessionGuard = SessionGuard()
    /// The brain session task and command ids belong to (set on connect).
    var brainSession: String?

    init() {
        let d = UserDefaults.standard
        mode = InputMode(rawValue: d.string(forKey: "mode") ?? "") ?? .background
        brainURL = d.string(forKey: "brainURL") ?? Freefall.defaultBrainURL
        provider = d.string(forKey: "provider") ?? "OpenAI"
        model = d.string(forKey: "model") ?? "gpt-6-luna"
        driveConsent = d.bool(forKey: "driveConsent")
        confirmRisky = d.object(forKey: "confirmRisky") as? Bool ?? true
        // Full access by default, and once for earlier installs (Dec 2026:
        // ask only about money and deleting what Freefall did not create).
        if !d.bool(forKey: "permissionsFullAccessDefault") {
            d.set(PermissionMode.fullAccess.rawValue, forKey: "permissions")
            d.set(true, forKey: "permissionsFullAccessDefault")
        }
        permissions = PermissionMode(rawValue: d.string(forKey: "permissions") ?? "") ?? .fullAccess
        countdown = d.object(forKey: "countdown") as? Int ?? 3
        showBuddy = d.object(forKey: "showBuddy") as? Bool ?? true
        // A new key: the old one defaulted to on, so every install starts independent.
        followCursor = d.object(forKey: "buddyFollowsCursor") as? Bool ?? false
        // Until Dec 2026 a slider (0 careful, 0.5, 1 fast) that nothing read.
        careful = d.object(forKey: "careful") as? Bool ?? (d.object(forKey: "speed") as? Double == 0)
        letModelSeeFreefall = d.bool(forKey: "seeFreefall")
        zeroRetention = d.bool(forKey: HistoryStore.zeroRetentionKey)
        onboarded = d.bool(forKey: "onboarded")
        learnFromTasks = d.object(forKey: "learnFromTasks") as? Bool ?? true
        captureMode = CaptureMode(rawValue: d.string(forKey: "captureMode") ?? "") ?? .defaultMode
        privateApp = d.string(forKey: "privateApp") ?? ""
        consent = Disclosure.Consent()
        // Before Settings offered a choice, the cloud Gemini Live was the
        // only default: a stored copy of it was never picked by anyone.
        let storedLive = d.string(forKey: "liveProvider")
        liveProvider = LiveProviders.forApp(
            storedLive == LiveProviders.gemini && !d.bool(forKey: Self.livePickedKey) ? nil : storedLive)
        liveByDefault = d.object(forKey: "liveByDefault") as? Bool ?? true
        autoStartBrain = d.object(forKey: "autoStartBrain") as? Bool ?? true
        // Silent by default, and once for earlier installs (Dec 2026:
        // Freefall heard its own voice and repeated the action). "Speak
        // replies" in Settings turns the voice back on.
        if !d.bool(forKey: "voiceOffDefault") {
            d.set(false, forKey: "voiceOn")
            d.set(true, forKey: "voiceOffDefault")
        }
        voiceOn = d.object(forKey: "voiceOn") as? Bool ?? false
        voiceEngine = SpeechSettings.Engine(rawValue: d.string(forKey: "voiceEngine") ?? "") ?? .system  // cloud is opt-in
        voiceName = d.string(forKey: "voiceName") ?? ""
        voiceRate = d.object(forKey: "voiceRate") as? Double ?? 0.5
        pointerTolerance = PointerTolerance(rawValue: d.string(forKey: "pointerTolerance") ?? "") ?? .standard
        var saved = HistoryStore.load()
        TaskBook.endOrphans(in: &saved, at: nil)  // cut off by a quit or a crash
        tasks = saved
        // Before the set existed a plain flag was stored. An old `true`
        // counts as accepted for the current recipients (Live off): turning
        // Live on, or a new company, asks again.
        consent = Disclosure.Consent.load(stored: d.stringArray(forKey: "disclosureRecipients"),
                                          legacyAccepted: d.bool(forKey: "disclosureAccepted"),
                                          legacyRecipients: { self.recipients(includeLive: false) })
        if d.object(forKey: "disclosureAccepted") != nil {
            d.set(consent.stored, forKey: "disclosureRecipients")
            d.removeObject(forKey: "disclosureAccepted")
        }
        mic.onLost = { [weak self] in
            guard let self else { return }
            if self.live { self.setLive(false) }
            if self.listening { self.stopListening() }
            self.overlay.model.showError("Microphone unavailable")
        }
        sessionGuard.onPause = { [weak self] _ in
            guard let self else { return }
            self.stop()
            if self.listening { self.stopListening() }  // the bar's mic button leaves it open
            if self.live { self.setLive(false) }
        }
    }

    var providerSpec: String { BrainLaunch.spec(provider: provider, model: model) }

    // MARK: - What leaves the Mac

    /// Who receives data: the model's company, the Live model's (only while
    /// Live is on), and OpenAI when its key is saved (speech-to-text and the
    /// safety check).
    func recipients(includeLive: Bool) -> [String] {
        // The brain the app starts inherits the app's environment, so a key
        // set there counts as much as one saved in the Keychain.
        let env = ProcessInfo.processInfo.environment
        let own = startsOwnBrain
        return Disclosure.recipients(
            provider: provider, model: model, liveProvider: includeLive ? LiveProviders.forApp(liveProvider) : nil,
            openAIKey: KeychainStore.has(account: "OPENAI_API_KEY") || (own && Disclosure.hasKey(["OPENAI_API_KEY"], env: env)),
            localBaseURL: localBaseURL, geminiKey: own && Disclosure.hasKey(["GEMINI_API_KEY", "GOOGLE_API_KEY"], env: env),
            speechBaseURL: brainBaseURL("openai-compatible"), ownBrain: own, brainURL: brainURL)
    }

    /// False when the user points the app at a brain they run themselves.
    var startsOwnBrain: Bool {
        guard let url = BrainLaunch.sessionURL(brainURL) else { return autoStartBrain }
        return autoStartBrain && BrainLaunch.localEndpoint(url.absoluteString) != nil
    }

    /// Where the Local (Ollama) model runs, as the brain will read it.
    var localBaseURL: String? { brainBaseURL("ollama") }

    func brainBaseURL(_ vendor: String) -> String? {
        let config = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/freefall/config.toml")
        return Disclosure.baseURL(vendor: vendor, env: ProcessInfo.processInfo.environment,
                                  configText: try? String(contentsOf: config, encoding: .utf8))
    }

    var disclosureText: String { Disclosure.firstRun(recipients: shownRecipients) }

    /// The app Private mode shares, nil when none is picked.
    var sharedApp: String? { privateApp.isEmpty ? nil : privateApp }

    var menuBarActivity: MenuBarActivity {
        MenuBarActivity(label: status == .connected ? label : .idle, microphoneOpen: listening || live)
    }

    /// The streaming indicator line, while connected.
    var sendingText: String {
        Disclosure.indicator(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                             active: menuBarActivity.isActive)
    }

    /// Apps Private mode can share: running apps with a Dock icon, not Freefall.
    static func shareableApps() -> [String] {
        let own = ProcessInfo.processInfo.processIdentifier
        let names = NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular && $0.processIdentifier != own }
            .compactMap(\.localizedName)
        return Array(Set(names)).sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    /// A capture change takes effect on a fresh session.
    func captureChanged(_ changed: Bool) {
        guard changed, session != nil else { return }
        connect()
    }

    func acceptDisclosure() {
        let wanted = needsDisclosure  // something tried to connect before
        let liveWanted = wantsLive
        consent.accept(shownRecipients)
        needsDisclosure = false
        wantsLive = false
        if liveWanted {
            setLive(true)  // connects too when needed
        } else if wanted || !pendingText.isEmpty || demo == .running {
            connect()
        }
    }

    /// Shown under the disclosure when it comes back: the companies added
    /// since the user last agreed (nil on the first run).
    var disclosureNewLine: String? {
        consent.accepted == nil ? nil : Disclosure.newRecipientsLine(consent.unaccepted(shownRecipients))
    }

    var menuBarTitle: String {
        Disclosure.menuBarTitle(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                                active: menuBarActivity.isActive)
    }

    /// What the session gets: Demo forces dry run whatever the mode switch says.
    var effectiveMode: InputMode {
        BrainLaunch.effectiveMode(requested: forcedMode ?? mode, provider: provider, driveConsent: driveConsent)
    }

    /// Keychain accounts handed to the brain we start, as environment variables
    /// of that process only: the selected provider's, the Live model's, and
    /// OpenAI's (speech-to-text, safety checker). Read only for our own brain.
    var keyAccountsForBrain: [String] {
        BrainLaunch.brainKeyAccounts(provider: provider, liveProvider: LiveProviders.forApp(liveProvider))
    }

    /// What to say when the app uses a brain it did not start.
    var externalBrainNote: String {
        let account = BrainLaunch.provider(named: provider).keyAccount
        return BrainLaunch.externalBrainNote(brainURL: brainURL, provider: provider,
                                             keySaved: account.map { KeychainStore.has(account: $0) } ?? false)
    }

    /// Plain-words check before a real run: does the picked provider have a key?
    var missingKey: String? {
        let p = BrainLaunch.provider(named: provider)
        guard let account = p.keyAccount, !KeychainStore.has(account: account) else { return nil }
        return "\(p.name) needs a key. Paste it in Settings > Models."
    }

    var current: TaskRecord? { tasks.first { $0.state == "active" } }
    var recent: [TaskRecord] { Array(tasks.filter { $0.state != "active" }.prefix(3)) }

    // MARK: - Session

    private var connectionAttempt = UUID()

    /// Start the local brain if needed (and allowed), then open the session.
    func connect() {
        let attempt = UUID()
        connectionAttempt = attempt
        session?.close()
        session = nil
        endOrphans()
        // Nothing is captured or sent before the user accepted the disclosure.
        guard disclosureAccepted else {
            status = .off
            dropSpeech()
            if listening { stopListening() }
            if live {  // no open mic while we wait; accepting turns Live back on
                endLive(notify: false)
                wantsLive = true
            }
            needsDisclosure = true
            showDisclosure()
            return
        }
        guard let url = BrainLaunch.sessionURL(brainURL) else {
            let why = "Enter a valid ws:// or wss:// address in Settings > Brain."
            status = .unreachable(why)
            brainNote = why
            failPending(why)
            return
        }
        status = .connecting
        guard autoStartBrain, BrainLaunch.localEndpoint(url.absoluteString) != nil else {
            brainNote = externalBrainNote  // keys are never pushed to a brain we did not start
            // Our own brain would hold the port and keep its keys: stop it first.
            DispatchQueue.global().async { [self] in
                brain.stop()
                DispatchQueue.main.async {
                    guard self.connectionAttempt == attempt else { return }
                    self.openSession(at: url, token: nil)
                }
            }
            return
        }
        brainNote = brain.running ? nil : "Starting the brain"
        let accounts = keyAccountsForBrain
        brain.ensure(brainURL: url.absoluteString, providerSpec: providerSpec, keys: { KeychainStore.keys(for: accounts) }) { [weak self] outcome in
            // A newer connect() owns the session now; this completion is stale.
            guard let self, self.connectionAttempt == attempt else { return }
            switch outcome {
            case .started:
                self.brainNote = nil
                self.openSession(at: url, token: self.brain.token)
            case .alreadyRunning:
                // Something we did not start holds the local brain port. With
                // auto-start on, the user expects our own brain: never stream
                // the screen to, or take commands from, an unknown program.
                let why = BrainLaunch.foreignBrainMessage(brainURL: url.absoluteString)
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
            case .failed(let why):
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
            }
        }
    }

    /// A key or the model changed: restart the brain we started so it picks them up.
    func brainSettingsChanged() {
        guard brain.running else {
            if session != nil { connect() }  // re-apply the effective mode (Demo = dry run)
            return
        }
        if demo == .running {  // its request went to the session that closes now
            demo = .failed("The model changed. Run the dry run again.")
            forcedMode = nil
            pendingText.removeAll()
        }
        // Close the session first, or the brain going away reads as a lost
        // connection and turns Live off.
        let attempt = UUID()
        connectionAttempt = attempt
        session?.close()
        session = nil
        status = .connecting
        DispatchQueue.global().async { [self] in
            brain.stop()
            DispatchQueue.main.async {
                if self.connectionAttempt == attempt { self.connect() }
            }
        }
    }

    func failPending(_ why: String) {
        pendingText.removeAll()
        dropSpeech()
        // Nobody is listening: close the mic.
        if listening { stopListening() }
        if live { endLive(notify: false) }
        if demo == .running {
            demo = .failed(why)
            forcedMode = nil  // the next session uses the mode the user picked
        }
    }

    /// Records of a session that is gone: stopped, and saved that way.
    func endOrphans() {
        guard TaskBook.endOrphans(in: &tasks, at: Date()) else { return }
        HistoryStore.save(tasks)
    }

    /// `token`: of the brain the app started; nil for any other brain.
    func openSession(at url: URL, token: String?) {
        session?.close()
        var cfg = SessionConfig()
        cfg.brainURL = url
        cfg.brainToken = token
        cfg.mode = effectiveMode
        cfg.driveConsent = driveConsent
        cfg.captureMode = captureMode
        cfg.targetApp = captureMode == .app ? sharedApp : nil  // Private mode: input and capture stay in that app
        cfg.confirmations = confirmRisky
        cfg.permissions = permissions
        cfg.captureEnabled = disclosureAccepted
        cfg.pointerTolerance = pointerTolerance
        cfg.careful = careful
        cfg.capture.includeOwnWindows = letModelSeeFreefall
        overlay.setVisibleToCapture(letModelSeeFreefall)
        cfg.speech = speechSettings
        // Read only when the cloud voice is picked; it stays in this process.
        cfg.speechKey = { KeychainStore.read(account: "OPENAI_API_KEY") }
        let s = ClientSession(config: cfg, overlay: overlay)
        s.events.connected = { [weak self, weak s] c in
            guard let self, let s, self.session === s else { return }
            self.status = .connected
            self.brainSession = c.session
            let queued = self.pendingText
            self.pendingText.removeAll()
            queued.forEach { self.session?.sendText($0) }
            self.sendHeldSpeech(to: s)
            if self.live { s.startLive(provider: LiveProviders.forApp(self.liveProvider), muted: self.micMuted) }  // a reconnect keeps Live on
            else { self.startLiveByDefault() }
        }
        s.events.disconnected = { [weak self, weak s] why in
            // A session we closed on purpose (reconnect, demo) reports late; ignore it.
            guard let self, let s, self.session === s else { return }
            self.status = .unreachable(why)
            self.endOrphans()
            self.failPending(why)
        }
        s.events.liveState = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            self.liveDetail = l.error ?? l.provider.map {
                LiveProviders.isLocal($0) ? "Listening hands free"
                    : "\($0.split(separator: ":").last ?? "") · \(Int((l.fps ?? 1).rounded())) fps"
            }
            if !l.on && self.live { self.endLive(notify: false) }
        }
        s.events.say = { [weak self] text in
            self?.demoSaid = text
            self?.lastReply = text
        }
        s.events.liveTranscript = { [weak self] t in
            if t.role == "agent" { self?.lastReply = t.text }
        }
        s.events.label = { [weak self] l in self?.label = BuddyState(label: l.label) }
        s.events.task = { [weak self] t in self?.taskUpdated(t) }
        s.events.commandDone = { [weak self] c, out in self?.commandDone(c, out) }
        s.events.clock = { [weak self] c in self?.clock(c) }
        s.events.killSwitch = { [weak self] in self?.endSession() }
        s.events.agentNotice = { n in Task { @MainActor in AgentNotifier.post(n) } }
        s.events.log = { NSLog("Freefall: %@", $0) }
        status = .connecting
        session = s
        s.start()
    }

    func ask(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        lastReply = nil
        if let session, status == .connected, disclosureAccepted {
            session.sendText(t)  // also resumes input after a stop
        } else {
            // Sent once the session is up (the brain may take a few seconds to start).
            pendingText.append(t)
            if status != .connecting { connect() }
        }
        draft = ""
    }

    // MARK: - First-run dry run

    var demoSaid = ""
    var demoTaskID: String?

    /// A safe first run: a dry-run session (nothing is posted to any app) with
    /// the picked model, or the scripted Demo model when no key is set.
    func runDemo() {
        if let missing = missingKey {
            demo = .failed(missing + " Or go back and pick the Demo model.")
            return
        }
        demo = .running
        demoInstant = false
        demoSaid = ""
        demoTaskID = nil
        forcedMode = .dryRun
        pendingText = ["Find the most obvious button on screen and say what it does. Dry run: do not change anything."]
        connect()
    }

    /// The first value moment, before any key: an instant command in a dry
    /// run. The brain matches "scroll down" before any model call, so it
    /// works with no model key and makes no network call.
    var demoInstant = false
    static let instantDemoText = "scroll down"

    func runInstantDemo() {
        demo = .running
        demoInstant = true
        demoSaid = ""
        demoTaskID = nil
        forcedMode = .dryRun
        pendingText = [Self.instantDemoText]
        connect()
    }

    /// Called from task updates; finishes the demo and returns to the chosen mode.
    func demoProgress(_ t: TaskUpdated) {
        guard demo == .running else { return }
        if demoTaskID == nil { demoTaskID = t.task_id }
        guard t.task_id == demoTaskID, t.state == "done" || t.state == "stopped" else { return }
        let key = TaskBook.run(session: brainSession, task: t.task_id)
        let planned = tasks.first { $0.run == key }?.steps.count ?? 0
        demo = t.state == "done" ? .done(planned: planned, said: demoSaid)
            : .failed(t.notes?.last ?? "The dry run stopped before it finished.")
        forcedMode = nil
        connect()
    }

    /// Leave a dry run that is still going (Skip in onboarding, Stop before
    /// it began): the next session uses the mode the user picked.
    func cancelDemo() {
        guard demo == .running else { return }
        demo = .idle
        forcedMode = nil
        demoTaskID = nil
        pendingText.removeAll()
    }

    func stop() {
        if demoTaskID == nil { cancelDemo() }
        pendingText.removeAll()  // a request still waiting for the brain is dropped too
        dropSpeech()
        if listening { stopListening() }  // the bar's mic button would leave it open, unheard
        session?.userStop()
    }

    // MARK: - Session (start and exit, like Skydive)

    /// Set by the app: hide the bar when a session ends.
    var sessionEnded: () -> Void = {}

    /// Freefall is in a session while a task runs, the mic is open or Live is on.
    var inSession: Bool { current != nil || listening || live }

    /// Start a session from ⌃⌥Space (or the app reopened): Live comes on when the
    /// user has turned it on themselves before (never the first time, so the mic
    /// never opens on its own); otherwise the bar waits for typing or ⌃Space.
    /// Returns whether Live is on.
    @discardableResult
    func startSession() -> Bool {
        if !live, defaults.bool(forKey: Self.liveOptInKey), demo != .running { setLive(true, byUser: false) }
        return live
    }

    /// Stop and exit: Esc twice, the logo's Stop or ⌃⌥Space again. The task
    /// stops, the mic closes, Live goes off for now (Start in Live mode stays
    /// as it was) and the bar hides.
    func endSession() {
        stop()
        if listening { stopListening() }
        if live { setLive(false) }
        session?.stopSpeaking()
        sessionEnded()
    }

    // MARK: - Live

    /// Live on: the mic streams continuously to the live model, which watches
    /// the screen and acts through the same safety gate and modes.
    /// UserDefaults key: the user has turned Live on themselves at least once.
    /// Starting in Live at launch needs it, so the microphone never opens on
    /// its own for someone who only agreed to push-to-talk.
    static let liveOptInKey = "liveOptedIn"
    /// UserDefaults key: the Live model was picked in Settings (not a default).
    static let livePickedKey = "liveProviderPicked"

    func setLive(_ on: Bool, byUser: Bool = true) {
        if !on { wantsLive = false }
        if on == live { return }
        if !on { endLive(notify: true); return }
        // The Live model's company must be in what the user accepted; if it
        // is new, ask first (accepting turns Live on). No audio or frame before.
        guard consent.covers(recipients(includeLive: true)) else {
            wantsLive = true
            needsDisclosure = true
            showDisclosure()
            return
        }
        if listening { stopListening() }
        if !micMuted {
            do { try openMic() } catch {
                overlay.model.showError("Microphone unavailable")
                return
            }
        }
        live = true
        overlay.model.micOpen = micOpen
        if byUser { defaults.set(true, forKey: Self.liveOptInKey) }
        liveDetail = "Starting"
        overlay.model.set(state: micMuted ? .idle : .listening)
        if let session, status == .connected {
            // After the end of a push to talk that is on its way (stopListening).
            DispatchQueue.main.async { [weak self, weak session] in
                guard let self, let session, self.live, self.session === session else { return }
                session.startLive(provider: LiveProviders.forApp(self.liveProvider), muted: self.micMuted)
            }
        } else if status != .connecting {
            connect()  // may end Live again when there is no brain
        }
    }

    /// Whether microphone audio may be captured and sent: while the talk keys
    /// are held, and in Live unless it is muted.
    static func micOpen(live: Bool, muted: Bool, listening: Bool) -> Bool { listening || (live && !muted) }
    var micOpen: Bool { Self.micOpen(live: live, muted: micMuted, listening: listening) }

    /// Live is on and hears nothing (what the bar and the notch show).
    var liveMuted: Bool { live && !micOpen }

    /// talk: the press being recorded (push to talk); nil in Live.
    private func openMic(talk id: UUID? = nil) throws {
        mic.onLevel = { [weak self] lv in
            DispatchQueue.main.async {
                guard let self, self.micOpen else { return }
                self.overlay.model.setMicLevel(lv)
            }
        }
        mic.onChunk = { [weak self] c in
            DispatchQueue.main.async {  // the audio thread must not touch the session
                guard let self else { return }
                if let id { self.pushToTalkChunk(c, talk: id); return }
                guard self.live, self.micOpen else { return }
                self.audioSeq &+= 1
                self.session?.sendAudio(c, seq: self.audioSeq)
            }
        }
        try mic.start()
    }

    /// The bar's mute button and ⌘D: close or reopen the microphone; Live stays on.
    func setMicMuted(_ muted: Bool) {
        guard muted != micMuted else { return }
        if live && listening {
            // Unmuted with the talk keys held: that request ends here, and its
            // last words and its end reach the brain first (stopListening).
            stopListening()
            DispatchQueue.main.async { [weak self] in self?.setMicMuted(muted) }
            return
        }
        if muted {
            micMuted = true  // before the mic stops, so its last samples are dropped
            mic.stop()
            overlay.model.micOpen = false
            overlay.model.setMicLevel(0)
            if status == .connected { session?.muteLive(true) }
            // Only from Listening: any other state may hold a confirmation.
            if overlay.model.state == .listening { overlay.model.set(state: .idle) }
        } else {
            if live {
                do { try openMic() } catch {
                    overlay.model.showError("Microphone unavailable")
                    return
                }
                overlay.model.micOpen = true
                if overlay.model.state == .idle { overlay.model.set(state: .listening) }
            }
            if status == .connected { session?.muteLive(false) }
            micMuted = false  // after the brain is told, so no sample arrives before that
        }
    }

    /// Once per launch: Live by default for streaming models, only when its
    /// key is saved, the consent already covers the live provider (never a
    /// disclosure prompt out of nowhere) and the user has turned Live on
    /// themselves before (the consent alone does not say "always-on mic").
    func startLiveByDefault() {
        guard liveByDefault, !liveAutoTried, !live, !listening, demo != .running else { return }
        liveAutoTried = true
        let spec = LiveProviders.forApp(liveProvider)
        // Local Live needs no key; a cloud one needs its key saved.
        let keyed = LiveProviders.isLocal(spec)
            || BrainLaunch.liveKeyAccount(spec).map { KeychainStore.has(account: $0) } ?? false
        guard keyed, consent.covers(recipients(includeLive: true)),
              defaults.bool(forKey: Self.liveOptInKey) else { return }
        setLive(true, byUser: false)
    }

    /// Settings > Voice > Live model. The brain gets only the key of the Live
    /// model it was started with, so a model that needs another key restarts it.
    func pickLive(_ spec: String) {
        defaults.set(true, forKey: Self.livePickedKey)
        let wasLive = live, keys = keyAccountsForBrain
        if wasLive { setLive(false) }
        liveProvider = spec
        if brain.running, keyAccountsForBrain != keys { brainSettingsChanged() }
        if wasLive { setLive(true) }
    }

    func endLive(notify: Bool) {
        guard live else { return }
        live = false
        overlay.model.micOpen = false
        liveDetail = nil
        if !listening { mic.stop() }  // push to talk while muted goes on until the keys are up
        if notify { session?.stopLive() }
        overlay.model.setMicLevel(0)
        overlay.model.set(state: .idle)
    }

    /// The user closed the disclosure without accepting: Live stays off.
    func declineDisclosure() {
        if needsDisclosure { wantsLive = false }
    }

    /// Push to talk: hold ⌃Space. In Live mode the mic is already open, unless it is muted.
    func startListening() {
        session?.stopSpeaking()  // the talk shortcut silences Freefall at once
        guard !micOpen else { return }
        guard disclosureAccepted else { needsDisclosure = true; showDisclosure(); return }
        dropSpeech()
        if status != .connecting, session == nil || status != .connected { connect() }
        guard status == .connected || status == .connecting else { return }  // the reason is on the bar
        let id = UUID()
        talk = id
        session?.resumeInput()
        do {
            try openMic(talk: id)
            listening = true
            overlay.model.micOpen = true
            overlay.model.setUnlessAsking(.listening)  // the answer to a question may be spoken
        } catch {
            talk = nil
            overlay.model.showError("Microphone unavailable")
        }
    }

    func stopListening() {
        guard listening else { return }
        mic.stop()
        listening = false
        overlay.model.micOpen = false
        overlay.model.setMicLevel(0)
        guard let id = talk else {  // stopped or disconnected while talking
            overlay.model.setUnlessAsking(.idle)
            return
        }
        overlay.model.setUnlessAsking(.thinking)
        // After the last chunk, which is on its way to the main queue too.
        DispatchQueue.main.async { [weak self] in
            guard let self, self.talk == id else { return }
            self.talk = nil
            if self.status == .connected { self.session?.endAudio() } else { self.pushToTalk.released() }  // sent when the brain answers
        }
    }

    /// What was said before the brain answered (it takes a few seconds to start).
    private var pushToTalk = HeldSpeech()
    /// The press being recorded; nil once released, stopped or disconnected.
    private var talk: UUID?

    private func dropSpeech() {
        pushToTalk.drop()
        talk = nil
    }

    private func pushToTalkChunk(_ c: Data, talk id: UUID) {
        guard talk == id else { return }
        guard status == .connected, let session else {
            pushToTalk.add(c)
            return
        }
        audioSeq &+= 1
        session.sendAudio(c, seq: audioSeq)
    }

    private func sendHeldSpeech(to s: ClientSession) {
        let (chunks, ended) = pushToTalk.take()
        for c in chunks {
            audioSeq &+= 1
            s.sendAudio(c, seq: audioSeq)
        }
        if ended { s.endAudio() }
    }

    // MARK: - Task bookkeeping

    func taskUpdated(_ t: TaskUpdated) {
        TaskBook.update(t, session: brainSession, mode: effectiveMode.rawValue, in: &tasks)
        HistoryStore.save(tasks)
        demoProgress(t)
    }

    func commandDone(_ c: WireCommand, _ out: ExecOutcome) {
        var s = Step(id: c.cmd_id, line: c.line, text: Step.words(for: c.line), status: out.ok ? .done : .failed, ok: out.ok, via: out.via)
        if let w = confirmStarted.removeValue(forKey: c.cmd_id) { s.waitedMs = Date().timeIntervalSince(w) * 1000 }
        TaskBook.record(s, session: brainSession, in: &tasks)
    }

    func clock(_ c: ClockReport) {
        guard let (i, j) = TaskBook.stepIndex(cmd: c.cmd_id, session: brainSession, in: tasks) else { return }
        tasks[i].steps[j].see = c.obs
        tasks[i].steps[j].send = c.net
        tasks[i].steps[j].think = c.inf
        tasks[i].steps[j].act = c.disp
        tasks[i].steps[j].app = c.app
        tasks[i].steps[j].check = c.fb
        HistoryStore.save(tasks)
    }
}

extension Step {
    /// Plain words for a command line ("click 712 116" -> "Clicked").
    static func words(for line: String) -> String {
        guard let c = CommandParser.parse(line)?.command else { return line }
        switch c {
        case .type(let t): return "Typed \"\(t)\""
        case .click: return "Clicked"
        case .double: return "Double-clicked"
        case .press(let k): return "Pressed \(k.joined(separator: "+"))"
        case .scroll: return "Scrolled"
        case .drag: return "Dragged"
        case .move: return "Moved"
        case .wait(let ms): return "Waited \(ms) ms"
        case .say(let t): return "Said \"\(t)\""
        case .done(let t): return t.isEmpty ? "Done" : t
        case .inspect: return "Looked closer"
        case .pressElement: return "Pressed"
        case .typeElement(_, let t): return "Typed \"\(t)\""
        case .focusElement: return "Focused"
        case .open(let name): return "Opened \(name)"
        case .pointAt(_, _, let l), .pointElement(_, let l): return l.isEmpty ? "Pointed" : "Pointed at \"\(l)\""
        case .circle: return "Circled"
        case .arrow: return "Drew an arrow"
        case .highlight: return "Highlighted"
        case .clearInk: return "Cleared the drawings"
        default: return line
        }
    }
}

enum HistoryStore {
    /// UserDefaults key of the zero-retention setting (also read by BrainProcess).
    static let zeroRetentionKey = "zeroRetention"
    static var zeroRetention: Bool { UserDefaults.standard.bool(forKey: zeroRetentionKey) }
    static var url: URL {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("Freefall")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("history.json")
    }
    static func load() -> [TaskRecord] {
        guard let d = try? Data(contentsOf: url) else { return [] }
        return (try? JSONDecoder().decode([TaskRecord].self, from: d)) ?? []
    }
    static func erase() { try? FileManager.default.removeItem(at: url) }
    static func save(_ t: [TaskRecord]) {
        if zeroRetention { return erase() }
        if let d = try? JSONEncoder().encode(Array(t.prefix(200))) { try? d.write(to: url, options: .atomic) }
    }
}

/// Permission checks; none of these prompt.
final class PermissionsModel: ObservableObject {
    @Published var screen = CGPreflightScreenCaptureAccess()
    @Published var accessibility = AXIsProcessTrusted()
    // Microphone state lives in MicrophonePermission (FreefallClient/Audio.swift).
    private var timer: Timer?

    func poll() {
        stopPolling()
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refresh() }
    }
    func stopPolling() {
        timer?.invalidate()
        timer = nil
    }
    func refresh() {
        screen = CGPreflightScreenCaptureAccess()
        accessibility = AXIsProcessTrusted()
    }
    static func open(_ pane: String) {
        // macOS lists an app under a privacy setting only after the app has asked for it.
        switch pane {
        case "Privacy_Microphone":
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
                return
            }
        case "Privacy_ScreenCapture":
            if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
        case "Privacy_Accessibility":
            if !AXIsProcessTrusted() {
                _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
            }
        default: break
        }
        if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") { NSWorkspace.shared.open(u) }
    }
}
