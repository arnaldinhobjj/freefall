import Foundation
import Testing

@testable import FreefallCore

@Suite struct InstructionsFileTests {
    @Test func readsTheBrainsFormat() {
        let text = "# How you want Freefall to work. One instruction per line.\n- Prefer Apple Mail\n\n* Reply in Portuguese\nPlain line\n-\n"
        #expect(InstructionsFile.lines(in: text) == ["Prefer Apple Mail", "Reply in Portuguese", "Plain line"])
        // The brain drops a final full stop and "•"; the editor must agree or a line looks new.
        #expect(InstructionsFile.lines(in: "• Prefer  Apple Mail. ") == ["Prefer Apple Mail"])
        let many = InstructionsFile.lines(in: String(repeating: "a\n", count: 30))
        #expect(many.count == 30 && !InstructionsFile.fits(many))  // shown in full, refused on Save
        #expect(!InstructionsFile.fits([String(repeating: "x", count: 241)]) && InstructionsFile.fits(["ok"]))
    }

    @Test func savesPrivatelyAndReadsBack() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ff-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("instructions.md")
        #expect(try InstructionsFile.load(from: url).isEmpty)
        try InstructionsFile.save(["One rule here"], to: url)
        try InstructionsFile.save(["Another rule", "Second rule"], to: url)  // replaces
        #expect(try InstructionsFile.load(from: url) == ["Another rule", "Second rule"])
        let mode = try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int
        #expect(mode == 0o600)
        #expect(try FileManager.default.contentsOfDirectory(atPath: dir.path) == ["instructions.md"])
        try Data([0xFF, 0xFE, 0xC3]).write(to: url)
        #expect(throws: (any Error).self) { try InstructionsFile.load(from: url) }  // unreadable is not empty
    }

    @Test func aRuleAddedByVoiceWhileEditingIsKept() {
        let out = InstructionsFile.merged(edited: ["A changed"], opened: ["A", "B"], onDisk: ["A", "B", "Spoken"])
        #expect(out == ["A changed", "Spoken"])  // B was deleted in the editor, Spoken is new
        // Forgotten by voice while the editor was open: it does not come back.
        #expect(InstructionsFile.merged(edited: ["A", "B"], opened: ["A", "B"], onDisk: ["B"]) == ["B"])
    }
}
