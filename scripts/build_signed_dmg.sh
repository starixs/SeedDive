#!/bin/sh
# Build, Developer ID sign, notarize, staple and verify dist/StarDive.dmg using
# Starixs's Apple Developer ID Application certificate (Team 2AR7MGAGB6).
#
#   scripts/build_signed_dmg.sh                sign + notarize + Gatekeeper verify
#   scripts/build_signed_dmg.sh --no-notarize  Developer ID sign only (local smoke)
#
# Defaults match raixis-desktop's macOS packaging convention (no secrets in repo):
#   FREEFALL_SIGN_ID              Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)
#   FREEFALL_EXPECTED_TEAM_ID     2AR7MGAGB6
#   FREEFALL_NOTARY_PROFILE       raixis-notary (unless FREEFALL_NOTARY_* or APPLE_API_* is set)
#   STARDIVE_OFFICIAL_RAIXIS_ONLY 1 (Raixis-only official UI; set 0 to include all open-source providers)
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

NO_NOTARIZE=0
for arg in "$@"; do
  case "$arg" in
    --no-notarize) NO_NOTARIZE=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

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

HOST_PY="$(pick_python)" || { echo "error: Python 3.11+ is required" >&2; exit 1; }

DEFAULT_TEAM_ID="2AR7MGAGB6"
DEFAULT_SIGN_ID="Developer ID Application: beijing starixs technology co ltd (${DEFAULT_TEAM_ID})"
DEFAULT_PROFILE="raixis-notary"

export FREEFALL_SIGN_ID="${FREEFALL_SIGN_ID:-${MACOS_SIGN_ID:-$DEFAULT_SIGN_ID}}"
export STARDIVE_EDITION="${STARDIVE_EDITION:-official}"
export STARDIVE_OFFICIAL_RAIXIS_ONLY="${STARDIVE_OFFICIAL_RAIXIS_ONLY:-${SEEDDIVE_OFFICIAL_RAIXIS_ONLY:-1}}"
export SEEDDIVE_OFFICIAL_RAIXIS_ONLY="$STARDIVE_OFFICIAL_RAIXIS_ONLY"
EXPECTED_TEAM="${FREEFALL_EXPECTED_TEAM_ID:-${APPLE_TEAM_ID:-$DEFAULT_TEAM_ID}}"

if [ "$NO_NOTARIZE" = 1 ]; then
  unset FREEFALL_NOTARY_PROFILE APPLE_KEYCHAIN_PROFILE FREEFALL_NOTARY_KEY FREEFALL_NOTARY_KEY_ID FREEFALL_NOTARY_ISSUER APPLE_API_KEY APPLE_API_KEY_ID APPLE_API_ISSUER
  echo "==> Preflight (Developer ID signature only, team $EXPECTED_TEAM)"
  "$HOST_PY" "$ROOT/scripts/dmg_brain.py" preflight --expected-team "$EXPECTED_TEAM" --skip-notary
else
  if [ -z "${FREEFALL_NOTARY_PROFILE:-}" ] && [ -z "${APPLE_KEYCHAIN_PROFILE:-}" ] \
     && [ -z "${FREEFALL_NOTARY_KEY:-}" ] && [ -z "${APPLE_API_KEY:-}" ]; then
    export FREEFALL_NOTARY_PROFILE="$DEFAULT_PROFILE"
  fi
  echo "==> Preflight (Developer ID signature + Apple notarization, team $EXPECTED_TEAM)"
  "$HOST_PY" "$ROOT/scripts/dmg_brain.py" preflight --expected-team "$EXPECTED_TEAM"
fi

"$ROOT/scripts/build_dmg.sh"

if [ "$NO_NOTARIZE" = 1 ]; then
  "$ROOT/scripts/check_dmg.sh" --require-signed --expected-team "$EXPECTED_TEAM" --expected-edition "$STARDIVE_EDITION" --allow-unnotarized
else
  "$ROOT/scripts/check_dmg.sh" --require-signed --expected-team "$EXPECTED_TEAM" --expected-edition "$STARDIVE_EDITION"
fi

# Publish-ready naming (`StarDive-macOS.dmg`) + optional Ed25519 update manifest signing.
DIST="${FREEFALL_DMG_DIST:-$ROOT/dist}"
cp "$DIST/StarDive.dmg" "$DIST/StarDive-macOS.dmg"
( cd "$DIST" && shasum -a 256 StarDive-macOS.dmg > SHA256SUMS )

RELEASE_KEY="${STARDIVE_RELEASE_KEY:-${SEEDDIVE_RELEASE_KEY:-}}"
if [ -z "$RELEASE_KEY" ]; then
  if [ -f "$HOME/.stardive-release-keys/release-ed25519.pk8.pem" ]; then
    RELEASE_KEY="$HOME/.stardive-release-keys/release-ed25519.pk8.pem"
  elif [ -f "$HOME/.seeddive-release-keys/release-ed25519.pk8.pem" ]; then
    RELEASE_KEY="$HOME/.seeddive-release-keys/release-ed25519.pk8.pem"
  else
    RELEASE_KEY="$HOME/.stardive-release-keys/release-ed25519.pk8.pem"
  fi
fi
if [ -f "$RELEASE_KEY" ]; then
  echo "==> Signing update manifest (stardive-update.json + .sig)"
  "$HOST_PY" "$ROOT/scripts/sign_update_manifest.py" sign \
    --macos-dmg "$DIST/StarDive-macOS.dmg" \
    --team-id "$EXPECTED_TEAM" \
    --key "$RELEASE_KEY" \
    --out-dir "$DIST"
  "$HOST_PY" "$ROOT/scripts/sign_update_manifest.py" verify --dir "$DIST"
else
  echo "==> Skipped update manifest signing (no private key at $RELEASE_KEY)"
fi
