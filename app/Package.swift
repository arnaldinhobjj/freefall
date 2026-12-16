// swift-tools-version: 6.0
// Freefall macOS client. Builds with Command Line Tools only (no Xcode):
//   swift build && swift test
import Foundation
import PackageDescription

let v5: [SwiftSetting] = [.swiftLanguageMode(.v5)]

// With Command Line Tools only, swift-testing's Testing.framework lives outside
// the default search path. Add it when present (no-op under full Xcode).
let cltFrameworks = "/Library/Developer/CommandLineTools/Library/Developer/Frameworks"
let hasCLTTesting = FileManager.default.fileExists(atPath: cltFrameworks + "/Testing.framework")
// The CLT copy of _Testing_Foundation ships without a module, so the
// Testing+Foundation cross-import overlay is turned off.
let testSwift: [SwiftSetting] = v5 + (hasCLTTesting
    ? [.unsafeFlags(["-F", cltFrameworks, "-Xfrontend", "-disable-cross-import-overlays"])] : [])
let testLink: [LinkerSetting] = hasCLTTesting ? [.unsafeFlags(["-F", cltFrameworks, "-Xlinker", "-rpath", "-Xlinker", cltFrameworks])] : []

// Release builds add Sparkle (auto-update) with FREEFALL_SPARKLE=1
// (scripts/bundle.sh). Without it the app builds with no network dependency
// and the "Check for Updates" item is hidden.
let sparkle = ProcessInfo.processInfo.environment["FREEFALL_SPARKLE"] == "1"
let appDeps: [Target.Dependency] = ["FreefallCore", "FreefallClient"]
    + (sparkle ? [.product(name: "Sparkle", package: "Sparkle")] : [])

let package = Package(
    name: "Freefall",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "FreefallCore", targets: ["FreefallCore"]),
        .library(name: "FreefallClient", targets: ["FreefallClient"]),
        .executable(name: "FreefallApp", targets: ["FreefallApp"]),
        .executable(name: "freefall-client", targets: ["freefall-client"]),
        .executable(name: "FixtureApp", targets: ["FixtureApp"]),
    ],
    dependencies: sparkle ? [.package(url: "https://github.com/sparkle-project/Sparkle", exact: "2.11.0")] : [],
    targets: [
        // Pure Foundation: protocol, parser, mapping, event planning, kill switch.
        .target(name: "FreefallCore", swiftSettings: v5),
        // macOS frameworks: capture, audio, executor, input tap, overlay, session.
        .target(
            name: "FreefallClient",
            dependencies: ["FreefallCore"],
            swiftSettings: v5,
            linkerSettings: [
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AppKit"),
                .linkedFramework("Carbon"),
            ]
        ),
        .executableTarget(
            name: "FreefallApp",
            dependencies: appDeps,
            swiftSettings: v5,
            linkerSettings: [.linkedFramework("Carbon"), .linkedFramework("Security")]
        ),
        .executableTarget(name: "freefall-client", dependencies: ["FreefallCore", "FreefallClient"], swiftSettings: v5),
        .executableTarget(name: "FixtureApp", swiftSettings: v5),
        .testTarget(name: "FreefallAppTests", dependencies: ["FreefallApp"], swiftSettings: testSwift, linkerSettings: testLink),
        .testTarget(name: "FreefallCoreTests", dependencies: ["FreefallCore"], swiftSettings: testSwift, linkerSettings: testLink),
        .testTarget(
            name: "FreefallClientTests", dependencies: ["FreefallCore", "FreefallClient"],
            swiftSettings: testSwift, linkerSettings: testLink),
    ]
)
