#!/bin/sh
# Build dist/StarDive.dmg: StarDive.app with its brain inside, for a Mac with
# no Command Line Tools, no Python and no clone (macOS 14+, Apple silicon).
#
#   scripts/build_dmg.sh             build, sign, and notarize when credentials are set
#   scripts/build_dmg.sh --check     then run scripts/check_dmg.sh on the result
#
# The build machine needs what `make app` needs (Command Line Tools with
# Swift 6, Python 3.11+ to run the helper) plus network for the pinned runtime
# and the pinned wheels. Signing and notarization are driven by environment
# variables (names only below, values never printed):
#
#   FREEFALL_SIGN_ID          "Developer ID Application: Name (TEAMID)", in the login keychain
#   FREEFALL_NOTARY_PROFILE   notarytool keychain profile (xcrun notarytool store-credentials NAME)
#     or FREEFALL_NOTARY_KEY + FREEFALL_NOTARY_KEY_ID + FREEFALL_NOTARY_ISSUER (App Store Connect API key)
#
# STARDIVE_EDITION=official builds the Raixis-only release.
# Without FREEFALL_SIGN_ID the app and DMG are ad-hoc signed and
# notarization is skipped (said clearly at the end). With FREEFALL_SIGN_ID and
# only part of the notary key set, the build stops. Output: dist/StarDive.dmg,
# dist/SHA256SUMS.
# Intermediate files: build/dmg/ (FREEFALL_DMG_WORK to move it).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${FREEFALL_DMG_WORK:-$ROOT/build/dmg}"
DIST="${FREEFALL_DMG_DIST:-$ROOT/dist}"
DMG="$DIST/StarDive.dmg"
CHECK=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg (see --help)"; exit 2 ;;
  esac
done

step() { printf '\n==> %s\n' "$1"; }
fail() { printf '\nerror: %s\n' "$1" >&2; exit 1; }
START=$(date +%s)

[ "$(uname -s)" = Darwin ] || fail "the DMG is built on macOS"
[ "$(uname -m)" = arm64 ] || fail "the bundled runtime is Apple silicon only for now; build on an Apple silicon Mac"
command -v swift >/dev/null 2>&1 || fail "Swift is missing on this build machine: xcode-select --install"

pick_python() {
  for p in "$ROOT/.venv/bin/python" "$(command -v python3.13 || true)" "$(command -v python3.12 || true)" \
           "$(command -v python3.11 || true)" "$(command -v python3 || true)"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$p"; return 0
    fi
  done
  return 1
}
HOST_PY="$(pick_python)" || fail "the build helper needs Python 3.11+ on the build machine (make brain-only, or brew install python)"
HELPER="$ROOT/scripts/dmg_brain.py"

MODE="$("$HOST_PY" "$HELPER" plan --field mode)"
IDENTITY="$("$HOST_PY" "$HELPER" plan --field identity)"
WHY="$("$HOST_PY" "$HELPER" plan --field why)"
step "Release plan: $MODE ($WHY)"
[ "$MODE" != error ] || fail "$WHY"

# ---------------------------------------------------------------- app
step "StarDive.app (release build)"
# Never a local identity in a DMG for other Macs: ad hoc, or FREEFALL_SIGN_ID.
# DMG ships only StarDive.app (skip FixtureApp and stardive-client compilation).
FREEFALL_BUNDLE_APP_ONLY="${FREEFALL_BUNDLE_APP_ONLY:-1}" FREEFALL_CONFIG=release FREEFALL_SIGNING=adhoc FREEFALL_LOCAL_SIGN=0 "$ROOT/app/scripts/bundle.sh"
mkdir -p "$WORK" "$DIST"
: > "$WORK/.metadata_never_index"
STAGE="$WORK/stage"
rm -rf "$STAGE"
mkdir -p "$STAGE"
ditto "$ROOT/app/build/StarDive.app" "$STAGE/StarDive.app"
APP="$STAGE/StarDive.app"
# Debug symbols carry this machine's build paths (object files, home folder):
# strip them before signing. check_dmg.sh greps the result for the build root.
strip -S "$APP/Contents/MacOS/StarDive"

# ---------------------------------------------------------------- brain
step "Bundled brain (pinned runtime and dependencies)"
"$HOST_PY" "$HELPER" stage --app "$APP" --cache "$WORK/cache"

step "Signature"
"$HOST_PY" "$HELPER" sign --app "$APP" --identity "$IDENTITY" --work "$WORK"

# Every build, not only with --check: a DMG never ships with this machine's paths.
step "Leak check"
"$HOST_PY" "$HELPER" leaks --app "$APP"

notarize() (  # file
  NOTARY_ARGS="$("$HOST_PY" "$HELPER" plan --field notary)"
  # One argument per line. Treat any wildcard characters in paths literally.
  IFS='
'
  set -f
  # shellcheck disable=SC2086
  xcrun notarytool submit "$1" $NOTARY_ARGS --wait --timeout 30m
)

DOUBLE_NOTARIZE="${FREEFALL_DOUBLE_NOTARIZE:-0}"
if [ "$MODE" = notarize ] && [ "$DOUBLE_NOTARIZE" = 1 ]; then
  step "Notarize and staple the app"
  ZIP="$WORK/StarDive-notarize.zip"
  rm -f "$ZIP"
  ditto -c -k --keepParent "$APP" "$ZIP"
  notarize "$ZIP"
  xcrun stapler staple "$APP"
  rm -f "$ZIP"
fi

# ---------------------------------------------------------------- dmg
# UDZO (zlib) cuts DMG packing from ~3 min (ULMO/LZMA over 228 MiB ONNX) to ~20 s.
# HFS+ + deterministic .DS_Store (scripts/dmg_layout.py) lays out StarDive.app on
# the left and Applications on the right with a Retina left-to-right drag guide,
# without invoking Finder AppleScript (works headless on CI and developer Macs).
DMG_FORMAT="${FREEFALL_DMG_FORMAT:-UDZO}"
step "StarDive.dmg ($DMG_FORMAT)"
ROOTDIR="$WORK/dmgroot"
RW_DMG="$WORK/StarDive-rw.dmg"
DMG_MNT="$WORK/dmgmnt"
cleanup_dmg_mount() {
  if [ -n "${DMG_MNT:-}" ] && [ -d "$DMG_MNT" ]; then
    hdiutil detach -quiet "$DMG_MNT" 2>/dev/null || hdiutil detach -force -quiet "$DMG_MNT" 2>/dev/null || true
  fi
}
trap cleanup_dmg_mount EXIT INT TERM

cleanup_dmg_mount
rm -rf "$ROOTDIR" "$RW_DMG" "$DMG_MNT" "$DMG"
mkdir -p "$ROOTDIR/.background" "$DMG_MNT"
ditto "$APP" "$ROOTDIR/StarDive.app"
ln -s /Applications "$ROOTDIR/Applications"
swift "$ROOT/scripts/make_dmg_background.swift" "$ROOTDIR/.background/background.tiff"
# Pre-allocate 64 KiB so writing .DS_Store in place on the HFS+ volume never hits ENOSPC.
dd if=/dev/zero of="$ROOTDIR/.DS_Store" bs=1024 count=64 2>/dev/null

hdiutil create -quiet -volname StarDive -srcfolder "$ROOTDIR" -fs HFS+ -format UDRW -ov "$RW_DMG"
hdiutil attach -quiet -nobrowse -readwrite -noverify -noautoopen -mountpoint "$DMG_MNT" "$RW_DMG"
"$HOST_PY" "$ROOT/scripts/dmg_layout.py" apply --volume "$DMG_MNT" --volname StarDive
bless --folder "$DMG_MNT" --openfolder "$DMG_MNT" >/dev/null 2>&1 || true
rm -rf "$DMG_MNT/.fseventsd" "$DMG_MNT/.Trashes" 2>/dev/null || true
sync
DETACHED=0
for _ in 1 2 3 4 5; do
  if hdiutil detach -quiet "$DMG_MNT" 2>/dev/null; then
    DETACHED=1
    break
  fi
  sleep 1
done
[ "$DETACHED" = 1 ] || hdiutil detach -force -quiet "$DMG_MNT"
trap - EXIT INT TERM

hdiutil convert -quiet "$RW_DMG" -format "$DMG_FORMAT" -ov -o "$DMG"
rm -rf "$ROOTDIR" "$RW_DMG" "$DMG_MNT" "$STAGE"
if [ -n "$IDENTITY" ]; then
  codesign --force --timestamp --sign "$IDENTITY" "$DMG"
fi
if [ "$MODE" = notarize ]; then
  step "Notarize and staple the DMG (covers StarDive.app inside)"
  notarize "$DMG"
  xcrun stapler staple "$DMG"
  xcrun stapler validate "$DMG"
  spctl --assess --type open --context context:primary-signature --verbose "$DMG"
fi
hdiutil verify -quiet "$DMG"
( cd "$DIST" && shasum -a 256 StarDive.dmg > SHA256SUMS )

# ---------------------------------------------------------------- done
END=$(date +%s)
SIZE=$(du -h "$DMG" | cut -f1 | tr -d ' ')
step "Built $DMG ($SIZE) in $((END - START)) s"
cat "$DIST/SHA256SUMS"
case "$MODE" in
  notarize) echo "    Developer ID signed, notarized and stapled (app and DMG)." ;;
  signed)
    echo "    Developer ID signed. NOTARIZATION SKIPPED: $WHY."
    echo "    Gatekeeper will block it on other Macs until it is notarized." ;;
  *)
    echo "    Ad-hoc signed. NOTARIZATION SKIPPED: $WHY."
    echo "    Fine on this Mac; on another Mac, Gatekeeper blocks a downloaded copy"
    echo "    (right-click > Open, or System Settings > Privacy & Security > Open Anyway)." ;;
esac
echo "    Check it: scripts/check_dmg.sh $DMG"
if [ "$CHECK" = 1 ]; then
  "$ROOT/scripts/check_dmg.sh" --expected-edition "${STARDIVE_EDITION:-opensource}" "$DMG"
fi
