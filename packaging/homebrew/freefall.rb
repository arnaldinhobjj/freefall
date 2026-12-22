# Homebrew cask for Freefall. The release workflow fills in version and
# sha256 and, when HOMEBREW_TAP_TOKEN is set, pushes this file to the tap
# repository arnaldinhobjj/homebrew-freefall (Casks/freefall.rb), so
#   brew install --cask arnaldinhobjj/freefall/freefall
# installs the notarized app.
cask "freefall" do
  version "VERSION"
  sha256 "SHA256"

  url "https://github.com/arnaldinhobjj/freefall/releases/download/v#{version}/Freefall-#{version}.dmg"
  name "Freefall"
  desc "Voice-driven computer agent for the menu bar"
  homepage "https://github.com/arnaldinhobjj/freefall"

  livecheck do
    url :url
    strategy :github_latest
  end

  auto_updates true
  depends_on arch: :arm64 # the release workflow builds Apple silicon only
  depends_on macos: ">= :sonoma"

  app "Freefall.app"

  # A menu-bar app with no Dock icon is usually running: quit it (and with it
  # its brain) before its files go.
  uninstall quit: "ai.freefall.app"

  zap trash: [
    "~/.freefall",
    "~/Library/Application Support/Freefall",
    "~/Library/Caches/ai.freefall.app",
    "~/Library/Caches/Freefall",
    "~/Library/HTTPStorages/ai.freefall.app",
    "~/Library/Logs/Freefall",
    "~/Library/Preferences/ai.freefall.app.plist",
    "~/Library/Saved Application State/ai.freefall.app.savedState",
  ]
end
