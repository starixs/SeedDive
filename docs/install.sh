#!/bin/sh
# Install StarDive, the source-available voice and screen agent, in one line:
#
#   curl -fsSL https://raw.githubusercontent.com/starixs/StarDive/main/docs/install.sh | sh
#
# macOS 14+ (Apple silicon): downloads StarDive-macOS.dmg (prefers the official China OSS mirror
# and falls back to www.starixs.com and GitHub Releases), checks it against
# SHA256SUMS from the same source, copies StarDive.app to /Applications (or
# ~/Applications when /Applications is not writable), and opens it with the
# normal macOS launch checks.
# Linux: puts the AppImage in ~/.local/bin/stardive after the same check.
# Windows: prints links to the desktop download page and CLI installer.
#
# A checksum that is missing or does not match stops the script before
# anything is mounted or installed. It never uses sudo.
#
# Optional settings (environment):
#   FREEFALL_INSTALL_DIR   where StarDive.app (macOS) or stardive (Linux) goes
#   FREEFALL_NO_OPEN=1     do not open the app when done
#   FREEFALL_RELEASE_URL   fetch release files from here instead (mirrors, tests)
#   FREEFALL_MIRROR        auto (default: China OSS -> starixs.com -> GitHub), cn, or github
#   FREEFALL_OS, FREEFALL_ARCH, FREEFALL_MACOS_VERSION   override host detection (tests)
set -eu

REPO='starixs/StarDive'
OSS_BASE='https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive'
SITE_BASE='https://www.starixs.com/downloads/stardive'
DMG_NAME=StarDive-macOS.dmg
APPIMAGE_NAME=StarDive-linux-x86_64.AppImage
MSI_NAME=StarDive-windows-x64.msi
SUMS_NAME=SHA256SUMS

TMP=""
MNT=""
STAGE=""
EXPLICIT_BASE=0
BASES=""
BASE=""

say() { printf '%s\n' "$*"; }
fail() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

cleanup() {
  if [ -n "$MNT" ]; then
    hdiutil detach -quiet "$MNT" >/dev/null 2>&1 || hdiutil detach -force -quiet "$MNT" >/dev/null 2>&1 || true
  fi
  if [ -n "$STAGE" ]; then
    if [ -e "$STAGE/previous.app" ] && [ ! -e "$DEST/StarDive.app" ]; then
      mv "$STAGE/previous.app" "$DEST/StarDive.app" || return 1
    fi
    rm -rf "$STAGE"
  fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
}

release_base() {
  if [ -n "${FREEFALL_RELEASE_URL:-}" ]; then
    BASE=${FREEFALL_RELEASE_URL%/}
    BASES="$BASE"
    EXPLICIT_BASE=1
    return
  fi
  case "$REPO" in
    *'{{'*) fail "this is the unrendered template of the installer; use the one-liner from the README" ;;
  esac
  GITHUB_BASE="https://github.com/$REPO/releases/latest/download"
  EXPLICIT_BASE=0
  case "${FREEFALL_MIRROR:-auto}" in
    auto)
      BASES="$OSS_BASE $SITE_BASE $GITHUB_BASE"
      BASE="$OSS_BASE"
      ;;
    cn)
      BASES="$OSS_BASE $SITE_BASE"
      BASE="$OSS_BASE"
      ;;
    github)
      BASES="$GITHUB_BASE"
      BASE="$GITHUB_BASE"
      ;;
    *)
      fail "FREEFALL_MIRROR must be auto, cn, or github (got ${FREEFALL_MIRROR})"
      ;;
  esac
}

# fetch_try <url> <file> [resume]: HTTPS only (file:// for a local mirror), redirects HTTPS only.
fetch_try() {
  case "$1" in
    https://*)
      if [ "${3:-0}" = 1 ]; then
        curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --retry 3 -C - -o "$2" "$1"
      else
        curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --retry 2 -o "$2" "$1"
      fi
      ;;
    *)
      curl -fsSL --proto '=https,file' --proto-redir '=https' --connect-timeout 15 --retry 2 -o "$2" "$1"
      ;;
  esac
}

fetch() {
  fetch_try "$1" "$2" "${3:-0}" \
    || fail "could not download $1 (is there a release with this file yet?)"
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "none"
  fi
}

lookup_expected_sha() {
  awk -v n="$1" '{ f = $2; sub(/^\*/, "", f); if (f == n) { print tolower($1); exit } }' "$TMP/$SUMS_NAME"
}

# verify <file> <name>: the file's SHA-256 must equal the line for <name> in SHA256SUMS.
verify() {
  expected=$(lookup_expected_sha "$2")
  [ -n "$expected" ] || fail "$2 is not listed in $SUMS_NAME; nothing was installed"
  case "$expected" in
    *[!0-9a-f]*) fail "$SUMS_NAME has a malformed line for $2; nothing was installed" ;;
  esac
  [ "${#expected}" -eq 64 ] || fail "$SUMS_NAME has a malformed line for $2; nothing was installed"
  actual=$(sha256_of "$1")
  [ "$actual" != "none" ] || fail "need sha256sum or shasum to check the download; nothing was installed"
  [ "$actual" = "$expected" ] || fail "checksum mismatch for $2 (expected $expected, got $actual); nothing was installed"
  say "Checksum OK ($2)"
}

download_checked() {
  TMP=$(mktemp -d "${TMPDIR:-/tmp}/stardive-install.XXXXXX")
  if [ "$EXPLICIT_BASE" = 1 ]; then
    say "Downloading $1"
    fetch "$BASE/$SUMS_NAME" "$TMP/$SUMS_NAME" 0
    fetch "$BASE/$1" "$TMP/$1" 1
    verify "$TMP/$1" "$1"
    return
  fi
  for cand in $BASES; do
    rm -f "$TMP/$SUMS_NAME" "$TMP/$1"
    say "Downloading $1 from $cand"
    if ! fetch_try "$cand/$SUMS_NAME" "$TMP/$SUMS_NAME" 0; then
      say "Mirror unavailable ($cand), trying next source..."
      continue
    fi
    if [ -z "$(lookup_expected_sha "$1")" ]; then
      say "$1 not listed at $cand, trying next source..."
      continue
    fi
    if ! fetch_try "$cand/$1" "$TMP/$1" 1; then
      say "Download interrupted from $cand, trying next source..."
      continue
    fi
    # Checksum mismatch or malformed SHA256SUMS always fails closed.
    verify "$TMP/$1" "$1"
    BASE="$cand"
    return
  done
  fail "could not download $1 from any mirror (tried: $BASES)"
}

install_macos() {
  ver=${FREEFALL_MACOS_VERSION:-$(sw_vers -productVersion 2>/dev/null || echo 0)}
  major=${ver%%.*}
  [ "$major" -ge 14 ] 2>/dev/null \
    || fail "StarDive for Mac currently only supports macOS 14 or later on Apple silicon (this Mac has macOS $ver). Intel Mac (macOS 14+) support is planned starting January 2027; contributors welcome at https://github.com/starixs/StarDive."
  arch=${FREEFALL_ARCH:-$(uname -m)}
  case "$arch" in
    arm64 | aarch64) ;;
    *)
      fail "StarDive for Mac currently only supports Apple silicon on macOS 14+ (this Mac is $arch). Intel Mac (macOS 14+) support is planned starting January 2027; contributors welcome at https://github.com/starixs/StarDive."
      ;;
  esac
  command -v hdiutil >/dev/null 2>&1 || fail "hdiutil not found"

  if [ -n "${FREEFALL_INSTALL_DIR:-}" ]; then
    DEST=$FREEFALL_INSTALL_DIR
  elif [ -w /Applications ]; then
    DEST=/Applications
  else
    DEST="$HOME/Applications"
    say "/Applications is not writable for this user, installing to $DEST"
  fi

  download_checked "$DMG_NAME"

  MNT="$TMP/mnt"
  mkdir "$MNT"
  hdiutil attach -nobrowse -readonly -noautoopen -quiet -mountpoint "$MNT" "$TMP/$DMG_NAME" \
    || fail "could not open $DMG_NAME"
  if [ ! -d "$MNT/StarDive.app" ] || [ -L "$MNT/StarDive.app" ]; then
    fail "StarDive.app is not in $DMG_NAME"
  fi
  package_id=$(plutil -extract CFBundleIdentifier raw "$MNT/StarDive.app/Contents/Info.plist" 2>/dev/null || true)
  [ "$package_id" = com.starixs.StarDive ] || fail "Unexpected app identity. Nothing was installed."
  [ -x "$MNT/StarDive.app/Contents/MacOS/StarDive" ] || fail "StarDive executable missing. Nothing was installed."

  mkdir -p "$DEST" || fail "cannot create $DEST"
  [ -w "$DEST" ] || fail "cannot write to $DEST"
  STAGE=$(mktemp -d "$DEST/.StarDive.install.XXXXXX")
  ditto "$MNT/StarDive.app" "$STAGE/StarDive.app" || fail "could not copy StarDive.app to $DEST"
  hdiutil detach -quiet "$MNT" >/dev/null 2>&1 || hdiutil detach -force -quiet "$MNT" >/dev/null 2>&1 || true
  MNT=""

  if [ -e "$DEST/StarDive.app" ] || [ -L "$DEST/StarDive.app" ]; then
    [ ! -L "$DEST/StarDive.app" ] || fail "Refusing to replace a symbolic link at $DEST/StarDive.app"
    mv "$DEST/StarDive.app" "$STAGE/previous.app" || fail "could not back up $DEST/StarDive.app"
  fi
  if ! mv "$STAGE/StarDive.app" "$DEST/StarDive.app"; then
    if [ -e "$STAGE/previous.app" ] && ! mv "$STAGE/previous.app" "$DEST/StarDive.app"; then
      backup="$STAGE/previous.app"
      STAGE=""
      fail "Could not install. Your previous app remains in $backup"
    fi
    fail "could not move StarDive.app into $DEST"
  fi
  say "Installed $DEST/StarDive.app"

  if pgrep -x StarDive >/dev/null 2>&1; then
    say "StarDive is running: quit it from the menu bar and open it again to use this version."
  fi
  if [ "${FREEFALL_NO_OPEN:-0}" != 1 ]; then
    open "$DEST/StarDive.app" || say "Open it from $DEST."
  fi
}

install_linux() {
  arch=${FREEFALL_ARCH:-$(uname -m)}
  case "$arch" in
    x86_64 | amd64) ;;
    *) fail "the Linux build is for x86_64; this machine is $arch" ;;
  esac
  DEST=${FREEFALL_INSTALL_DIR:-"$HOME/.local/bin"}

  download_checked "$APPIMAGE_NAME"

  mkdir -p "$DEST" || fail "cannot create $DEST"
  chmod 755 "$TMP/$APPIMAGE_NAME"
  mv "$TMP/$APPIMAGE_NAME" "$DEST/stardive" || fail "could not write $DEST/stardive"
  say "Installed $DEST/stardive"
  case ":$PATH:" in
    *":$DEST:"*) say "Run: stardive" ;;
    *) say "Run: $DEST/stardive (or add $DEST to your PATH)" ;;
  esac
}

main() {
  trap cleanup EXIT
  trap 'exit 130' INT TERM
  command -v curl >/dev/null 2>&1 || fail "curl not found"
  release_base
  os=${FREEFALL_OS:-$(uname -s)}
  case "$os" in
    Darwin | darwin) install_macos ;;
    Linux | linux) install_linux ;;
    MINGW* | MSYS* | CYGWIN* | Windows* | windows)
      say "For the Windows desktop app with voice control (EXE), visit https://www.starixs.com/downloads/stardive/en"
      say "For the Windows command-line client (MSI), download and run"
      say "  $BASE/$MSI_NAME"
      say "Check it against $BASE/$SUMS_NAME"
      ;;
    *) fail "no StarDive build for $os" ;;
  esac
}

# Everything runs from here, so a download cut short by the network runs nothing.
main "$@"
