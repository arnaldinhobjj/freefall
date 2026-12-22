import Foundation

/// Your custom instructions, `~/.freefall/instructions.md`: one per line, the
/// same file and format the brain reads and writes (src/freefall/instructions.py).
public enum InstructionsFile {
    public static let maxLines = 20
    public static let maxChars = 240

    public static var url: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".freefall/instructions.md")
    }

    /// The instructions in some text: headings, blank lines and list marks go.
    public static func lines(in text: String) -> [String] {
        let all = text.components(separatedBy: .newlines).compactMap { raw -> String? in
            var s = raw.trimmingCharacters(in: .whitespaces)
            if s.hasPrefix("#") { return nil }
            if s.hasPrefix("- ") || s.hasPrefix("* ") { s = String(s.dropFirst(2)).trimmingCharacters(in: .whitespaces) }
            return s.isEmpty || s == "-" ? nil : String(s.prefix(maxChars))
        }
        return Array(all.prefix(maxLines))
    }

    public static func load(from url: URL = InstructionsFile.url) -> [String] {
        (try? String(contentsOf: url, encoding: .utf8)).map(lines(in:)) ?? []
    }

    /// What to save: the edited lines, plus any that Freefall added to the
    /// file ("remember that...") since it was opened for editing.
    public static func merged(edited: [String], opened: [String], onDisk: [String]) -> [String] {
        let new = onDisk.filter { !opened.contains($0) && !edited.contains($0) }
        return Array((edited + new).prefix(maxLines))
    }

    public static func save(_ lines: [String], to url: URL = InstructionsFile.url) throws {
        let fm = FileManager.default
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        let text = "# How you want Freefall to work. One instruction per line.\n"
            + lines.prefix(maxLines).map { "- \($0)\n" }.joined()
        // Private from the first byte, then swapped in whole.
        let tmp = url.deletingLastPathComponent().appendingPathComponent(".instructions-\(UUID().uuidString)")
        guard fm.createFile(atPath: tmp.path, contents: Data(text.utf8), attributes: [.posixPermissions: 0o600]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        guard rename(tmp.path, url.path) == 0 else {
            try? fm.removeItem(at: tmp)
            throw CocoaError(.fileWriteUnknown)
        }
    }
}
