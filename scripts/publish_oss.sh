#!/bin/sh
# Upload verified SeedDive release artifacts from dist/ to Starixs's public
# Aliyun OSS download mirror (oss://starixs-downloads/seeddive/).
#
# Upload order is intentional:
#   1. Re-verify seeddive-update.json + .sig + SHA-256 against the shipped key.
#   2. Upload immutable versioned installer (v<ver>/SeedDive-macOS.dmg) first,
#      then the flat latest installer (SeedDive-macOS.dmg) and SHA256SUMS.
#   3. Upload seeddive-update.json.sig and seeddive-update.json LAST so clients
#      checking for updates never observe a manifest ahead of its binary.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="${FREEFALL_DMG_DIST:-$ROOT/dist}"
BUCKET="${SEEDDIVE_OSS_BUCKET:-starixs-downloads}"
PREFIX="${SEEDDIVE_OSS_PREFIX:-seeddive}"

if ! command -v aliyun >/dev/null 2>&1; then
  echo "error: aliyun CLI is required (brew install aliyun-cli)" >&2
  exit 1
fi

HOST_PY="$ROOT/.venv/bin/python"
[ -x "$HOST_PY" ] || HOST_PY="$(command -v python3)"

for f in SeedDive-macOS.dmg seeddive-update.json seeddive-update.json.sig SHA256SUMS; do
  if [ ! -f "$DIST/$f" ]; then
    echo "error: missing $DIST/$f (run 'make dmg-signed' first)" >&2
    exit 1
  fi
done

echo "==> Verifying update manifest & SHA-256 before upload"
"$HOST_PY" "$ROOT/scripts/sign_update_manifest.py" verify --dir "$DIST"
TAG="$("$HOST_PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$DIST/seeddive-update.json")"
echo "==> Publishing $TAG to oss://$BUCKET/$PREFIX/"

run_oss() {
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    aliyun oss "$@"
}

# 1. Immutable versioned installer (long cache)
run_oss cp -f "$DIST/SeedDive-macOS.dmg" "oss://$BUCKET/$PREFIX/$TAG/SeedDive-macOS.dmg" \
  --meta 'Content-Type:application/x-apple-diskimage#Cache-Control:public, max-age=31536000, immutable'

# 2. Flat latest installer (short/no cache so download button always gets latest)
run_oss cp -f "$DIST/SeedDive-macOS.dmg" "oss://$BUCKET/$PREFIX/SeedDive-macOS.dmg" \
  --meta 'Content-Type:application/x-apple-diskimage#Cache-Control:no-cache'

# 3. Checksums
run_oss cp -f "$DIST/SHA256SUMS" "oss://$BUCKET/$PREFIX/SHA256SUMS" \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache'

# 4. Versioned + latest manifest signature & manifest LAST
run_oss cp -f "$DIST/seeddive-update.json.sig" "oss://$BUCKET/$PREFIX/$TAG/seeddive-update.json.sig" \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/seeddive-update.json" "oss://$BUCKET/$PREFIX/$TAG/seeddive-update.json" \
  --meta 'Content-Type:application/json; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/seeddive-update.json.sig" "oss://$BUCKET/$PREFIX/seeddive-update.json.sig" \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/seeddive-update.json" "oss://$BUCKET/$PREFIX/seeddive-update.json" \
  --meta 'Content-Type:application/json; charset=utf-8#Cache-Control:no-cache, must-revalidate'

echo "==> Published $TAG:"
echo "    https://www.starixs.com/downloads/seeddive/SeedDive-macOS.dmg"
echo "    https://www.starixs.com/downloads/seeddive/$TAG/SeedDive-macOS.dmg"
echo "    https://www.starixs.com/downloads/seeddive/seeddive-update.json"
echo "    https://www.starixs.com/downloads/seeddive/seeddive-update.json.sig"
