# Homebrew cask template, filled at release: the Release workflow sets `version`
# and `sha256` (the SHA-256 of StarDive-macOS.dmg as listed in SHA256SUMS) and
# attaches the filled stardive.rb to the release. The zero placeholder below
# never matches a real download, so an unfilled cask fails closed.
cask "stardive" do
  version "0.0.0"
  sha256 "0000000000000000000000000000000000000000000000000000000000000000"

  url "https://github.com/starixs/StarDive/releases/download/v#{version}/StarDive-macOS.dmg",
      verified: "github.com/starixs/StarDive/"
  name "StarDive"
  desc "Voice and screen assistant for Doubao Seed"
  homepage "https://starixs.github.io/StarDive/"

  livecheck do
    url :url
    strategy :github_latest
  end

  depends_on arch: :arm64
  depends_on macos: ">= :sonoma"

  app "StarDive.app"

  zap trash: [
    "~/.config/stardive",
    "~/.stardive",
    "~/Library/Application Support/StarDive",
    "~/Library/Logs/StarDive",
    "~/Library/Preferences/com.starixs.StarDive.plist",
  ]

  caveats <<~EOS
    StarDive is not notarized yet. The first time you open it, macOS blocks it:
    open System Settings > Privacy & Security and click Open Anyway.
  EOS
end
