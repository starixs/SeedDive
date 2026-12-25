#!/bin/sh
# Prove a StarDive.dmg works on this Mac without any outside Python:
# mount it read-only, run the app's own self-test from the mounted volume with
# a PATH that has no Homebrew, pyenv, uv or system Python, and check that the
# app started its bundled brain, picked the Demo model and finished a dry run.
#
#   scripts/check_dmg.sh [path/to/StarDive.dmg]      default: dist/StarDive.dmg
#   scripts/check_dmg.sh --require-signed [--expected-team TEAMID] [--expected-edition official|opensource] [--allow-unnotarized] [path/to/StarDive.dmg]
#
# Uses only tools every Mac has (hdiutil, codesign, plutil, grep). Writes the
# self-test output (result.json, brain.log, three onboarding PNGs) to
# a new run directory under build/dmg/check/ (FREEFALL_CHECK_OUT to move it). Nothing is clicked or
# typed, no permission is asked, no key is read, the user's settings and
# history are untouched (see app/Sources/FreefallApp/SelfTest.swift).
set -eu
# Resolved (pwd -P), as dmg_brain.py resolves the paths it builds from, so a
# checkout reached through a symlink is still found by the leak check below.
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
DMG=""
REQUIRE_SIGNED=0
REQUIRE_APP_STAPLED=0
ALLOW_UNNOTARIZED=0
EXPECTED_TEAM=""
EXPECTED_EDITION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --require-signed) REQUIRE_SIGNED=1; shift ;;
    --require-app-stapled) REQUIRE_APP_STAPLED=1; shift ;;
    --allow-unnotarized) ALLOW_UNNOTARIZED=1; shift ;;
    --expected-team)
      [ $# -ge 2 ] || { echo "FAIL: --expected-team requires a value" >&2; exit 2; }
      EXPECTED_TEAM="$2"; shift 2 ;;
    --expected-edition)
      [ $# -ge 2 ] || { echo "FAIL: --expected-edition requires a value" >&2; exit 2; }
      EXPECTED_EDITION="$2"; shift 2 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    -*) echo "FAIL: unknown option: $1" >&2; exit 2 ;;
    *) DMG="$1"; shift ;;
  esac
done
DMG="${DMG:-$ROOT/dist/StarDive.dmg}"
OUTPUT_ROOT="${FREEFALL_CHECK_OUT:-$ROOT/build/dmg/check}"
MNT="$ROOT/build/dmg/mnt"
CLEAN_PATH=/bin:/sbin

fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }
[ -f "$DMG" ] || fail "no DMG at $DMG (run scripts/build_dmg.sh)"
mkdir -p "$OUTPUT_ROOT" "$MNT"
OUT="$(mktemp -d "$OUTPUT_ROOT/run.XXXXXX")"
CHECK_HOME="$(cd "$OUT" && pwd -P)/home"
mkdir -m 700 "$CHECK_HOME"
echo "== self-test output: $OUT"

echo "== mount $DMG (read-only)"
hdiutil attach -quiet -nobrowse -readonly -noautoopen -mountpoint "$MNT" "$DMG"
trap 'hdiutil detach -quiet "$MNT" 2>/dev/null || hdiutil detach -quiet -force "$MNT" 2>/dev/null || true' EXIT INT TERM
APP="$MNT/StarDive.app"
PY="$APP/Contents/Resources/brain/python/bin/python3"
[ -x "$PY" ] || fail "no bundled brain at $PY"
[ -L "$MNT/Applications" ] && [ "$(readlink "$MNT/Applications")" = "/Applications" ] \
  || fail "missing /Applications symlink in $DMG"
[ -f "$MNT/.background/background.tiff" ] || fail "missing DMG background image in $DMG"
echo "== DMG installer layout (StarDive left -> Applications right)"
"$PY" -I -B "$ROOT/scripts/dmg_layout.py" verify "$MNT" \
  || fail "DMG Finder layout is missing or not left-to-right"
APP_EDITION="$(plutil -extract StarDiveEdition raw -o - "$APP/Contents/Info.plist")" || fail "missing StarDiveEdition"
case "$APP_EDITION" in opensource|official) ;; *) fail "invalid StarDiveEdition" ;; esac
echo "   edition:      $APP_EDITION"
if [ -n "$EXPECTED_EDITION" ] && [ "$APP_EDITION" != "$EXPECTED_EDITION" ]; then
  fail "expected StarDiveEdition=$EXPECTED_EDITION in $APP/Contents/Info.plist, got $APP_EDITION"
fi
codesign --verify --strict --deep "$APP" || fail "the app's signature does not verify"
SIGN_INFO="$(codesign -dvv "$APP" 2>&1)"
echo "   signature ok: $(printf '%s\n' "$SIGN_INFO" | grep -E '^(Authority|Signature)=' | head -1)"
echo "   team id:      $(printf '%s\n' "$SIGN_INFO" | grep -E '^TeamIdentifier=' | head -1)"
echo "   runtime flags: $(printf '%s\n' "$SIGN_INFO" | grep -o 'flags=[^ ]*' | head -1)"
if [ "$REQUIRE_SIGNED" = 1 ]; then
  printf '%s\n' "$SIGN_INFO" | grep -q '^Authority=Developer ID Application:' \
    || fail "expected a Developer ID Application signature on $APP"
  if [ -n "$EXPECTED_TEAM" ]; then
    printf '%s\n' "$SIGN_INFO" | grep -q "^TeamIdentifier=${EXPECTED_TEAM}\$" \
      || fail "expected TeamIdentifier=$EXPECTED_TEAM on $APP"
  fi
fi
if spctl --assess --type execute "$APP" 2>/dev/null; then
  echo "   Gatekeeper: accepted"
else
  if [ "$REQUIRE_SIGNED" = 1 ] && [ "$ALLOW_UNNOTARIZED" = 0 ]; then
    fail "Gatekeeper rejected $APP (is it Developer ID signed and notarized?)"
  fi
  echo "   Gatekeeper: not accepted (expected for an ad-hoc or un-notarized build)"
fi
if [ "$REQUIRE_SIGNED" = 1 ] && [ "$ALLOW_UNNOTARIZED" = 0 ]; then
  xcrun stapler validate "$DMG" >/dev/null || fail "notarization ticket is not stapled to $DMG"
  if xcrun stapler validate "$APP" >/dev/null 2>&1; then
    echo "   stapler:    app and DMG notarization tickets valid"
  elif [ "$REQUIRE_APP_STAPLED" = 1 ]; then
    fail "notarization ticket is not stapled to $APP"
  else
    echo "   stapler:    DMG notarization ticket valid (app verified by Gatekeeper)"
  fi
fi

echo "== no build paths inside the app (the build root anywhere, the home folder in our files)"
[ -n "${HOME:-}" ] || fail "HOME is not set"
HOME_P="$(cd "$HOME" && pwd -P)"
LEAKS="$(grep -r -l -a -F -e "$ROOT" "$APP" 2>/dev/null | head -5 || true)"
[ -z "$LEAKS" ] || fail "the build root inside the app (strip or rebuild): $LEAKS"
# The home folder is checked in the files we build, as dmg_brain.py does: not
# in the bundled runtime's prebuilt PyPI wheels, built on their makers'
# machines (on GitHub's macOS runners every build has the same home folder,
# theirs and ours). The brain's own package and dist-info inside it are checked on
# their own, and must be there. find -prune: grep's --exclude-dir matches
# folder names anywhere, not this one path.
RUNTIME="$APP/Contents/Resources/brain/python"
OWN_PKG=""
OWN_DIST=""
for d in "$RUNTIME"/lib/python3*/site-packages/freefall; do [ -d "$d" ] && OWN_PKG="$d"; done
for d in "$RUNTIME"/lib/python3*/site-packages/stardive-*.dist-info; do [ -d "$d" ] && OWN_DIST="$d"; done
[ -n "$OWN_PKG" ] || fail "no brain package (site-packages/freefall) inside the app"
BRAIN_EDITION="$(env -i PATH="$CLEAN_PATH" HOME="$CHECK_HOME" "$PY" -I -B -c 'from freefall.edition import is_official_build; print("official" if is_official_build() else "opensource")')"
[ "$APP_EDITION" = "$BRAIN_EDITION" ] || fail "app ($APP_EDITION) and brain ($BRAIN_EDITION) editions disagree"
[ -n "$OWN_DIST" ] || fail "no stardive dist-info in the app's site-packages"
LEAKS="$({
  find "$APP" -path "$RUNTIME" -prune -o -type f -exec grep -l -a -F -e "$HOME" -e "$HOME_P" {} +
  grep -r -l -a -F -e "$HOME" -e "$HOME_P" "$OWN_PKG" "$OWN_DIST"
} 2>/dev/null | head -5 || true)"
[ -z "$LEAKS" ] || fail "the home folder inside our own files (strip or rebuild): $LEAKS"
echo "   none"

echo "== no outside Python on the self-test PATH ($CLEAN_PATH)"
if env -i PATH="$CLEAN_PATH" /bin/sh -c 'command -v python3 || command -v python || command -v uv' >/dev/null; then
  fail "a Python or uv is reachable on $CLEAN_PATH"
fi
echo "   none"

echo "== StarDive --self-test (onboarding > Demo model > disclosure > dry run)"
START=$(date +%s)
# Keep service discovery, consent and model settings away from a running app.
env -i HOME="$CHECK_HOME" CFFIXED_USER_HOME="$CHECK_HOME" USER="${USER:-}" LOGNAME="${LOGNAME:-}" PATH="$CLEAN_PATH" \
  "$APP/Contents/MacOS/StarDive" --self-test "$OUT" >"$OUT/self-test.out" 2>"$OUT/self-test.err" || true
END=$(date +%s)
[ -f "$OUT/result.json" ] || { cat "$OUT/self-test.err" >&2; fail "the self-test wrote no result"; }

field() { plutil -extract "$1" raw -o - "$OUT/result.json" 2>/dev/null || echo ""; }
OK="$(field ok)"
GATE="$(field disclosure_gate_held)"
DEMO="$(field demo)"
PROVIDER="$(field provider_spec)"
EXE="$(field brain_executable)"
BUNDLED="$(field brain_bundled)"
LINE="$(grep -m1 '^brain python:' "$OUT/brain.log" || true)"
echo "   provider:  $PROVIDER"
echo "   disclosure: dry run asked before accepting it held at the gate (no brain, no session, no frame): $GATE"
echo "   brain:     $EXE (bundled=$BUNDLED)"
echo "   brain log: $LINE"
echo "   dry run:   $DEMO, $(field planned_steps) steps planned in $(field seconds) s (self-test total $((END - START)) s)"
echo "   said:      $(field said)"

# The brain reports sys.executable as it was launched, which can differ from
# PY by a symlinked folder on the way (/var and /private/var, a symlinked
# checkout). Compare folders resolved on both sides; the file name is kept.
resolve() {
  d="$(dirname -- "$1")"
  if [ -d "$d" ]; then printf '%s/%s\n' "$(cd "$d" && pwd -P)" "$(basename -- "$1")"; else printf '%s\n' "$1"; fi
}
PY_R="$(resolve "$PY")"
LOGGED="${LINE#brain python: }"
LOGGED="${LOGGED%% (Python *}"

[ "$PROVIDER" = "fake:demo" ] || fail "onboarding did not reach the Demo model"
[ "$GATE" = "true" ] || fail "something connected before the disclosure was accepted"
[ "$BUNDLED" = "true" ] && [ "$(resolve "$EXE")" = "$PY_R" ] || fail "the app did not start its bundled brain"
case "$LINE" in
  "brain python: "*" (Python "*", bundled in StarDive.app)") ;;
  *) fail "the brain's startup log does not name the bundled interpreter" ;;
esac
[ "$(resolve "$LOGGED")" = "$PY_R" ] || fail "the brain's startup log names another interpreter: $LOGGED"
[ "$OK" = "true" ] && [ "$DEMO" = "done" ] || fail "the dry run did not finish: $DEMO"
echo "PASS ($OUT)"
