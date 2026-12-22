import AppKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct AXSearchTests {
    @Test func targetSetButNotFoundReadsNoApp() {
        // Whatever app is frontmost, a missing target never falls back to it.
        let missing = "freefall-no-such-app-\(UUID().uuidString)"
        #expect(AXSearch.app(target: missing) == nil)
        let m = Mapping(shotW: 1280, shotH: 831, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2))
        let (name, els) = AXSearch.elements(of: AXSearch.app(target: missing), mapping: m)
        #expect(name == nil && els.isEmpty)
        #expect(AXSearch.windowRects(of: AXSearch.app(target: missing), mapping: m).isEmpty)
    }

    @Test func boundTargetThatExitedReadsNoApp() throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sleep")
        p.arguments = ["5"]
        try p.run()
        let id = try #require(ProcessIdentity.of(p.processIdentifier))
        // A command-line process is no NSRunningApplication, so nil is fine
        // here; it must never be some other process.
        let alive = AXSearch.app(target: "sleep", bound: id)
        #expect(alive == nil || alive?.processIdentifier == p.processIdentifier)
        p.terminate()
        p.waitUntilExit()
        #expect(AXSearch.app(target: "sleep", bound: id) == nil)  // never another process, never the frontmost app
    }

    @Test func boundTargetWinsOverName() throws {
        let me = ProcessInfo.processInfo.processIdentifier
        let id = try #require(ProcessIdentity.of(me))
        // The name points at Finder; only the bound instance (or nothing, as
        // the test runner is no GUI app) may be read, never Finder.
        let a = AXSearch.app(target: "Finder", bound: id)
        #expect(a == nil || a?.processIdentifier == me)
        #expect(a?.bundleIdentifier != "com.apple.finder")
    }

    @Test func stateReportsNoOtherFrontmostAppWhileATargetIsSet() {
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: true, targetPID: 20) == nil)
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: true, targetPID: nil) == nil)
        #expect(ClientSession.reportedFrontmost(name: "FixtureApp", pid: 20, hasTarget: true, targetPID: 20) == "FixtureApp")
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: false, targetPID: nil) == "Mail")
    }

    @Test func secureFieldsAreNeverListed() {
        #expect(AXSearch.isSecure(role: "AXTextField", subrole: "AXSecureTextField"))
        #expect(AXSearch.isSecure(role: "AXSecureTextField", subrole: ""))
        #expect(!AXSearch.isSecure(role: "AXTextField", subrole: ""))
    }

    /// Whole screen: an element another app's window covers is not on the frame.
    @Test func onlyWhatTheFrontAppShowsCounts() {
        let windows: [(pid: pid_t, frame: CGRect)] = [
            (7, CGRect(x: 0, y: 0, width: 100, height: 100)), (5, CGRect(x: 0, y: 0, width: 400, height: 400)),
        ]
        #expect(!AXSearch.visible(CGPoint(x: 50, y: 50), pid: 5, windows: windows))
        #expect(AXSearch.visible(CGPoint(x: 200, y: 200), pid: 5, windows: windows))
        #expect(AXSearch.visible(CGPoint(x: 900, y: 10), pid: 5, windows: windows))
        // An open menu lies over every window, also another app's.
        #expect(AXSearch.inMenu("AXMenuItem") && AXSearch.inMenu("AXMenuBarItem") && !AXSearch.inMenu("AXMenuButton"))
    }

    @Test func elementStepsNeedTheirAppInFrontOnTheWholeScreen() {
        let exec = Executor(mode: .background)
        exec.frontmostPID = { 4242 }
        let node = AXNode.application(pid: 1)
        let old = ElementSnapshot(role: "AXButton", name: "", frame: [0, 0, 10, 10], enabled: true, pid: 1)
        #expect(exec.executeElement(.pressElement(n: 1), node: node, expected: old, mapping: nil).error == "off_target_element")
        #expect(exec.postedCount == 0)
    }
}
