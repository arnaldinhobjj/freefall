import Foundation

/// Your custom instructions, `~/.freefall/instructions.md`: one per line, the
/// same file and format the brain reads and writes (src/freefall/instructions.py).
public enum InstructionsFile {
    public static let maxLines = 20
    public static let maxChars = 240

    public static var url: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".freefall/instructions.md")
    }

    /// One instruction, cleaned the way instructions.py `clean` does, so a
    /// line reads the same to both; without the length cap.
    static func clean(_ raw: String) -> String {
        var s = Substring(raw.split(whereSeparator: \.isWhitespace).joined(separator: " "))
        while let c = s.first, "-*• ".contains(c) { s.removeFirst() }
        while let c = s.last, " .".contains(c) { s.removeLast() }
        return String(s)
    }

    /// Every instruction in some text, uncapped: the editor never hides one.
    public static func lines(in text: String) -> [String] {
        text.components(separatedBy: .newlines).compactMap { raw -> String? in
            if raw.trimmingCharacters(in: .whitespaces).hasPrefix("#") { return nil }
            let s = clean(raw)
            return s.isEmpty ? nil : s
        }
    }

    /// No file: none. A file that cannot be read throws, so it is never
    /// mistaken for an empty one and overwritten.
    public static func load(from url: URL = InstructionsFile.url) throws -> [String] {
        guard FileManager.default.fileExists(atPath: url.path) else { return [] }
        return lines(in: try String(contentsOf: url, encoding: .utf8))
    }

    /// Few and short enough for the brain to use all of them.
    public static func fits(_ lines: [String]) -> Bool {
        lines.count <= maxLines && lines.allSatisfy { $0.count <= maxChars }
    }

    /// What to save: the edited lines, without any that Freefall was told to
    /// forget since the file was opened, plus any it was told to remember.
    public static func merged(edited: [String], opened: [String], onDisk: [String]) -> [String] {
        let kept = edited.filter { !opened.contains($0) || onDisk.contains($0) }
        return kept + onDisk.filter { !opened.contains($0) && !edited.contains($0) }
    }

    public static func save(_ lines: [String], to url: URL = InstructionsFile.url) throws {
        let fm = FileManager.default
        try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        let text = "# How you want Freefall to work. One instruction per line.\n"
            + lines.map { "- \($0)\n" }.joined()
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
