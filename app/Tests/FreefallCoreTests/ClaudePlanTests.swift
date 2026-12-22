import Foundation
import Testing
@testable import FreefallCore

@Suite struct ClaudePlanTests {
    @Test func providerIsKeyFreeAndNotTheDefault() {
        let p = BrainLaunch.provider(named: ClaudePlan.providerName)
        #expect(p.vendor == "claude-code" && p.keyAccount == nil && !p.scripted)
        #expect(BrainLaunch.spec(provider: p.name, model: "") == "claude-code:default")
        #expect(BrainLaunch.spec(provider: p.name, model: "haiku") == "claude-code:haiku")
        #expect(BrainLaunch.providers[0].name != ClaudePlan.providerName)
    }

    @Test func findsClaudeNotCodex() {
        #expect(ClaudePlan.find(path: "/opt/x", home: "/h", cwd: "/w", isTrusted: { $0 == "/opt/x/claude" }) == "/opt/x/claude")
        #expect(ClaudePlan.find(path: nil, home: "/h", cwd: "/w", isTrusted: { $0 == "/h/.claude/local/claude" }) ==
                "/h/.claude/local/claude")
        #expect(ClaudePlan.find(path: "/opt/x", home: "/h", cwd: "/w", isTrusted: { $0.hasSuffix("/codex") }) == nil)
        #expect(ClaudePlan.find(path: nil, home: "/h", explicit: "claude", cwd: "/w", isTrusted: { _ in true }) == nil)
    }

    @Test func statusGetsNoKeys() {
        let env = ["HOME": "/h", "ANTHROPIC_API_KEY": "x", "CODEX_HOME": "/c", "CLAUDE_CONFIG_DIR": "/d"]
        let out = ClaudePlan.childEnvironment(env, claude: "/h/.local/bin/claude", home: "/h", isSafeFolder: { _ in true })
        #expect(out["ANTHROPIC_API_KEY"] == nil && out["CODEX_HOME"] == nil)
        #expect(out["CLAUDE_CONFIG_DIR"] == "/d" && out["HOME"] == "/h")
    }

    @Test func statusBecomesACategory() {
        #expect(ClaudePlan.classify(output: "{\"loggedIn\": true, \"email\": \"a@b.c\"}") == .signedIn)
        #expect(ClaudePlan.classify(output: "{\"loggedIn\": false}") == .signedOut)
        #expect(ClaudePlan.classify(output: "error: unknown command") == .unknown)
        #expect(ClaudePlan.SignIn.signedIn.usable && !ClaudePlan.SignIn.unknown.usable)
    }
}
