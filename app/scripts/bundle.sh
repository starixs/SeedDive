#!/bin/sh
# Build StarDive.app and FixtureApp.app into app/build/.
#
#   scripts/bundle.sh                  release build, ad-hoc signature
#   FREEFALL_CONFIG=debug scripts/bundle.sh debug build (faster, smaller disk use)
#   FREEFALL_SIGN_ID="Developer ID Application: Name (TEAMID)" scripts/bundle.sh
#                                      Developer ID signature with hardened runtime
#                                      and a secure timestamp (ready to notarize)
#   FREEFALL_SIGNING=stable scripts/bundle.sh
#                                      a stable identity, so macOS keeps the app's
#                                      privacy permissions across rebuilds (this Mac
#                                      only). `make app` uses this (public #831).
#                                      Which identity: the local one if this Mac
#                                      already has it (from an earlier build), else
#                                      your Apple Development identity when there is
#                                      exactly one, else a self-signed one that
#                                      local-identity.sh creates in its own keychain.
#                                      FREEFALL_LOCAL_SIGN=1 is the older name.
#   FREEFALL_SIGNING=adhoc (the default here, and `make app-adhoc`)
#                                      ad-hoc signature: every rebuild drops the
#                                      permissions. The DMG build (scripts/build_dmg.sh)
#                                      never uses a local identity.
#   STARDIVE_EDITION=opensource|official
#                                      opensource (default): keep all upstream providers,
#                                      ChatGPT plan (Codex CLI) and local CLI account checks.
#                                      official: stamp StarDiveEdition=official into the
#                                      signed Info.plist to hide ChatGPT/OpenAI entries and
#                                      third-party CLI probing in official release packages.
#   STARDIVE_OFFICIAL_RAIXIS_ONLY=1    compile with -DSTARDIVE_OFFICIAL_RAIXIS_ONLY
#                                      (and -DSEEDDIVE_OFFICIAL_RAIXIS_ONLY) so official
#                                      packaged builds expose only Raixis sign-in
#                                      (falls back to SEEDDIVE_OFFICIAL_RAIXIS_ONLY;
#                                      open-source source builds default to 0).
#
# Notarization is a separate, manual step (xcrun notarytool); this script never
# uploads anything.
set -eu
cd "$(dirname "$0")/.."

CONFIG="${FREEFALL_CONFIG:-release}"
SIGN_ID="${FREEFALL_SIGN_ID:-}"
EDITION="${STARDIVE_EDITION:-opensource}"
case "$EDITION" in
  opensource|official) ;;
  *) echo "error: STARDIVE_EDITION must be opensource or official, not $EDITION" >&2; exit 2 ;;
esac
OUT="build"
# A secure timestamp needs a certificate Apple's timestamp server accepts; a local one has none.
TIMESTAMP="--timestamp"
SIGN_KC=""
# The user's keychain search list, one path per line, without the quotes
# `security list-keychains` prints around each.
keychains() { security list-keychains -d user | sed -e 's/^[[:space:]]*"//' -e 's/"[[:space:]]*$//'; }
# Set the search list to the paths on stdin, each one argument (never eval).
set_keychains() {
  set --
  while IFS= read -r kc; do
    [ -n "$kc" ] && set -- "$@" "$kc"
  done
  security list-keychains -d user -s "$@"
}
# Which stable identity. Reads `security find-identity -v -p codesigning` on
# stdin; $1 is 1 when the local signing keychain already exists. Prints
# "local", or "dev <SHA-1> <name>" for the only Apple Development identity.
# The local one wins when it exists: switching identity would drop the grants
# it already holds once more.
sign_choice() {
  if [ "$1" = 1 ]; then cat >/dev/null; echo local; return; fi
  devs="$(grep -E '^[[:space:]]*[0-9]+\) [0-9A-F]{40} "Apple Development: [^"]+"$' || true)"
  if [ -n "$devs" ] && [ "$(printf '%s\n' "$devs" | wc -l | tr -d ' ')" = 1 ]; then
    printf '%s\n' "$devs" | sed -E 's/^[[:space:]]*[0-9]+\) ([0-9A-F]{40}) "(.*)"$/dev \1 \2/'
  else
    echo local
  fi
}

SIGNING="${FREEFALL_SIGNING:-adhoc}"
[ "${FREEFALL_LOCAL_SIGN:-0}" = 1 ] && SIGNING=stable
case "$SIGNING" in
  adhoc|stable) ;;
  *) echo "error: FREEFALL_SIGNING must be adhoc or stable, not $SIGNING" >&2; exit 2 ;;
esac
LOCAL_KC="$HOME/Library/Keychains/stardive-signing.keychain-db"
SIGNED_WITH=""
if [ -n "$SIGN_ID" ]; then
  SIGNED_WITH="the identity in FREEFALL_SIGN_ID"
elif [ "$SIGNING" = stable ]; then
  have_local=0
  [ -f "$LOCAL_KC" ] && have_local=1
  choice="$(security find-identity -v -p codesigning 2>/dev/null | sign_choice "$have_local")"
  TIMESTAMP="--timestamp=none"  # a local build needs no secure timestamp (and no network)
  case "$choice" in
    dev\ *)
      SIGN_ID="$(printf '%s\n' "$choice" | cut -d' ' -f2)"
      SIGNED_WITH="your Apple Development identity ($(printf '%s\n' "$choice" | cut -d' ' -f3-))"
      ;;
    *)
      # Read before local-identity.sh: creating its keychain adds it to the list.
      OLD_KCS="$(keychains)"
      trap 'printf "%s\n" "$OLD_KCS" | set_keychains' EXIT
      SIGN_ID="$(scripts/local-identity.sh)"
      SIGN_KC="$LOCAL_KC"
      SIGNED_WITH="the local identity \"StarDive Local Signing\" (its own keychain, $LOCAL_KC)"
      # codesign only finds identities on the user's keychain search list, so add
      # the signing keychain while this script runs; the trap puts the list back.
      printf '%s\n%s\n' "$OLD_KCS" "$SIGN_KC" | set_keychains
      echo "    While it builds, this keychain is added to your keychain search list (security list-keychains);"
      echo "    your list is put back when the build ends."
      ;;
  esac
fi

sign() {
  if [ -n "$SIGN_KC" ]; then codesign --keychain "$SIGN_KC" "$@"; else codesign "$@"; fi
}

OFFICIAL_RAIXIS_ONLY="${STARDIVE_OFFICIAL_RAIXIS_ONLY:-${SEEDDIVE_OFFICIAL_RAIXIS_ONLY:-0}}"

swift_build() {
  if [ "$OFFICIAL_RAIXIS_ONLY" = 1 ]; then
    swift build -c "$CONFIG" -Xswiftc -DSTARDIVE_OFFICIAL_RAIXIS_ONLY -Xswiftc -DSEEDDIVE_OFFICIAL_RAIXIS_ONLY "$@"
  else
    swift build -c "$CONFIG" "$@"
  fi
}

if [ "$OFFICIAL_RAIXIS_ONLY" = 1 ]; then
  echo "==> swift build -c $CONFIG [official Raixis-only] (FreefallApp, FixtureApp, stardive-client)"
else
  echo "==> swift build -c $CONFIG (FreefallApp, FixtureApp, stardive-client)"
fi
swift_build --product FreefallApp
swift_build --product FixtureApp
swift_build --product stardive-client
BIN="$(swift_build --show-bin-path)"

make_app() {
  name="$1"; exe="$2"; plist="$3"; ents="$4"; icon="${5:-}"
  app="$OUT/$name.app"
  rm -rf "$app"
  mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
  cp "$BIN/$exe" "$app/Contents/MacOS/$name"
  cp "$plist" "$app/Contents/Info.plist"
  if [ -n "$icon" ]; then
    cp "$icon" "$app/Contents/Resources/$(basename "$icon")"
  fi
  if [ "$name" = StarDive ]; then
    if [ "$EDITION" = official ]; then
      plutil -replace StarDiveEdition -string official "$app/Contents/Info.plist"
    fi
    # The benchmark's model picks (best overall, best value, best local per
    # provider), read by the app for its defaults and the Models page.
    ditto Resources/StarDive "$app/Contents/Resources/StarDive"
    for region in en zh-Hans; do
      ditto "Resources/$region.lproj" "$app/Contents/Resources/$region.lproj"
    done
    mkdir -p "$app/Contents/Resources/Licenses"
    cp ../LICENSE ../NOTICE.md ../LICENSES/Freefall-MIT.txt "$app/Contents/Resources/Licenses/"
    cp ../src/freefall/model_picks.json "$app/Contents/Resources/model_picks.json"
  fi
  printf 'APPL????' > "$app/Contents/PkgInfo"
  if [ -n "$SIGN_ID" ]; then
    sign --force --options runtime "$TIMESTAMP" --entitlements "$ents" --sign "$SIGN_ID" "$app"
  else
    codesign --force --options runtime --entitlements "$ents" --sign - "$app"
  fi
  codesign --verify --strict "$app"
  echo "    built $app ($(codesign -dv "$app" 2>&1 | grep -E '^(Identifier|Signature)' | tr '\n' ' '))"
}

mkdir -p "$OUT"
: > "$OUT/.metadata_never_index"
make_app "StarDive" FreefallApp Resources/StarDive-Info.plist Resources/StarDive.entitlements Resources/AppIcon.icns
make_app "FixtureApp" FixtureApp Resources/FixtureApp-Info.plist Resources/FixtureApp.entitlements
# Headless client next to the apps, same signature.
cp "$BIN/stardive-client" "$OUT/stardive-client"
if [ -n "$SIGN_ID" ]; then
  sign --force --options runtime "$TIMESTAMP" --sign "$SIGN_ID" "$OUT/stardive-client"
else
  codesign --force --options runtime --sign - "$OUT/stardive-client"
fi

plutil -lint "$OUT/StarDive.app/Contents/Info.plist" "$OUT/FixtureApp.app/Contents/Info.plist" >/dev/null
echo "==> done: $OUT/StarDive.app $OUT/FixtureApp.app $OUT/stardive-client (edition=$EDITION)"
if [ -z "$SIGN_ID" ]; then
  echo "    signing: ad hoc. Each rebuild drops macOS permissions (Screen Recording, Accessibility, Microphone)."
  echo "    make app signs with a stable identity so they stay; FREEFALL_SIGN_ID signs with a Developer ID (docs/app.md)."
elif [ "$SIGNING" = stable ] && [ "$SIGNED_WITH" != "the identity in FREEFALL_SIGN_ID" ]; then
  echo "    signing: $SIGNED_WITH."
  echo "    Why: macOS ties Screen Recording, Accessibility and Microphone to the signature, so with a stable"
  echo "    one they survive rebuilds. Builds signed this way run only on this Mac."
  echo "    Undo: make app-adhoc (ad-hoc signature, permissions drop on each rebuild)."
  if [ -n "$SIGN_KC" ]; then
    echo "    Remove the local identity: make forget-signing (then allow StarDive again after the next build)."
  fi
fi
