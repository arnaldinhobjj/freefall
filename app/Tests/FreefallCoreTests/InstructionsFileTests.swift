import Foundation
import Testing

@testable import FreefallCore

@Suite struct InstructionsFileTests {
    @Test func readsTheBrainsFormat() {
        let text = "# How you want Freefall to work. One instruction per line.\n- Prefer Apple Mail\n\n* Reply in Portuguese\nPlain line\n-\n"
        #expect(InstructionsFile.lines(in: text) == ["Prefer Apple Mail", "Reply in Portuguese", "Plain line"])
        #expect(InstructionsFile.lines(in: String(repeating: "a\n", count: 30)).count == InstructionsFile.maxLines)
        #expect(InstructionsFile.lines(in: String(repeating: "x", count: 500))[0].count == InstructionsFile.maxChars)
    }

    @Test func savesPrivatelyAndReadsBack() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ff-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("instructions.md")
        #expect(InstructionsFile.load(from: url).isEmpty)
        try InstructionsFile.save(["One rule here"], to: url)
        try InstructionsFile.save(["Another rule", "Second rule"], to: url)  // replaces
        #expect(InstructionsFile.load(from: url) == ["Another rule", "Second rule"])
        let mode = try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int
        #expect(mode == 0o600)
        #expect(try FileManager.default.contentsOfDirectory(atPath: dir.path) == ["instructions.md"])
    }

    @Test func aRuleAddedByVoiceWhileEditingIsKept() {
        let out = InstructionsFile.merged(edited: ["A changed"], opened: ["A", "B"], onDisk: ["A", "B", "Spoken"])
        #expect(out == ["A changed", "Spoken"])  // B was deleted in the editor, Spoken is new
    }
}
