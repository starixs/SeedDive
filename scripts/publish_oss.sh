#!/bin/sh
# Upload verified StarDive release artifacts from dist/ to Starixs's public
# Aliyun OSS download mirror (oss://starixs-downloads/stardive/).
#
# Upload order is intentional:
#   1. Re-verify stardive-update.json + .sig + SHA-256 against the shipped key.
#   2. Upload immutable versioned installer (v<ver>/StarDive-macOS.dmg) first,
#      then the flat latest installer (StarDive-macOS.dmg) and SHA256SUMS.
#   3. Upload stardive-update.json.sig and stardive-update.json LAST so clients
#      checking for updates never observe a manifest ahead of its binary.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="${FREEFALL_DMG_DIST:-$ROOT/dist}"
BUCKET="${STARDIVE_OSS_BUCKET:-${SEEDDIVE_OSS_BUCKET:-starixs-downloads}}"
ENDPOINT="${STARDIVE_OSS_ENDPOINT:-${SEEDDIVE_OSS_ENDPOINT:-oss-cn-hangzhou.aliyuncs.com}}"
PREFIX="${STARDIVE_OSS_PREFIX:-${SEEDDIVE_OSS_PREFIX:-stardive}}"

if ! command -v aliyun >/dev/null 2>&1; then
  echo "error: aliyun CLI is required (brew install aliyun-cli)" >&2
  exit 1
fi

HOST_PY="$ROOT/.venv/bin/python"
[ -x "$HOST_PY" ] || HOST_PY="$(command -v python3)"

for f in StarDive-macOS.dmg stardive-update.json stardive-update.json.sig SHA256SUMS; do
  if [ ! -f "$DIST/$f" ]; then
    echo "error: missing $DIST/$f (run 'make dmg-signed' or 'make dmg-signed-cn' first)" >&2
    exit 1
  fi
done

echo "==> Verifying update manifest & SHA-256 before upload"
"$HOST_PY" "$ROOT/scripts/sign_update_manifest.py" verify --dir "$DIST"
TAG="$("$HOST_PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$DIST/stardive-update.json")"
echo "==> Publishing $TAG to oss://$BUCKET/$PREFIX/ (public-read)"

run_oss() {
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    aliyun oss "$@"
}

# 1. Immutable versioned installers (long cache, explicit public-read ACL)
run_oss cp -f "$DIST/StarDive-macOS.dmg" "oss://$BUCKET/$PREFIX/$TAG/StarDive-macOS.dmg" \
  --acl public-read \
  --meta 'Content-Type:application/x-apple-diskimage#Cache-Control:public, max-age=31536000, immutable'

# 2. Flat latest installers (short/no cache so download button always gets latest)
run_oss cp -f "$DIST/StarDive-macOS.dmg" "oss://$BUCKET/$PREFIX/StarDive-macOS.dmg" \
  --acl public-read \
  --meta 'Content-Type:application/x-apple-diskimage#Cache-Control:no-cache'

if [ -f "$DIST/StarDive-windows-x64.msi" ]; then
  run_oss cp -f "$DIST/StarDive-windows-x64.msi" "oss://$BUCKET/$PREFIX/$TAG/StarDive-windows-x64.msi" \
    --acl public-read \
    --meta 'Content-Type:application/x-msi#Cache-Control:public, max-age=31536000, immutable'
  run_oss cp -f "$DIST/StarDive-windows-x64.msi" "oss://$BUCKET/$PREFIX/StarDive-windows-x64.msi" \
    --acl public-read \
    --meta 'Content-Type:application/x-msi#Cache-Control:no-cache'
fi

if [ -f "$DIST/StarDive-linux-x86_64.AppImage" ]; then
  run_oss cp -f "$DIST/StarDive-linux-x86_64.AppImage" "oss://$BUCKET/$PREFIX/$TAG/StarDive-linux-x86_64.AppImage" \
    --acl public-read \
    --meta 'Content-Type:application/octet-stream#Cache-Control:public, max-age=31536000, immutable'
  run_oss cp -f "$DIST/StarDive-linux-x86_64.AppImage" "oss://$BUCKET/$PREFIX/StarDive-linux-x86_64.AppImage" \
    --acl public-read \
    --meta 'Content-Type:application/octet-stream#Cache-Control:no-cache'
fi

# 3. Checksums
run_oss cp -f "$DIST/SHA256SUMS" "oss://$BUCKET/$PREFIX/SHA256SUMS" \
  --acl public-read \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache'

# 4. Versioned + latest manifest signature & manifest LAST
run_oss cp -f "$DIST/stardive-update.json.sig" "oss://$BUCKET/$PREFIX/$TAG/stardive-update.json.sig" \
  --acl public-read \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/stardive-update.json" "oss://$BUCKET/$PREFIX/$TAG/stardive-update.json" \
  --acl public-read \
  --meta 'Content-Type:application/json; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/stardive-update.json.sig" "oss://$BUCKET/$PREFIX/stardive-update.json.sig" \
  --acl public-read \
  --meta 'Content-Type:text/plain; charset=utf-8#Cache-Control:no-cache, must-revalidate'
run_oss cp -f "$DIST/stardive-update.json" "oss://$BUCKET/$PREFIX/stardive-update.json" \
  --acl public-read \
  --meta 'Content-Type:application/json; charset=utf-8#Cache-Control:no-cache, must-revalidate'

echo "==> Verifying anonymous public download & Range support on China OSS mirror"
env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
  "$HOST_PY" "$ROOT/scripts/upload_oss.py" \
    --dir "$DIST" \
    --bucket "$BUCKET" \
    --endpoint "$ENDPOINT" \
    --prefix "$PREFIX" \
    --verify-only

OSS_BASE="https://$BUCKET.$ENDPOINT/$PREFIX"
echo "==> Published $TAG (China OSS direct):"
echo "    $OSS_BASE/StarDive-macOS.dmg"
echo "    $OSS_BASE/$TAG/StarDive-macOS.dmg"
if [ -f "$DIST/StarDive-windows-x64.msi" ]; then
  echo "    $OSS_BASE/StarDive-windows-x64.msi"
  echo "    $OSS_BASE/$TAG/StarDive-windows-x64.msi"
fi
if [ -f "$DIST/StarDive-linux-x86_64.AppImage" ]; then
  echo "    $OSS_BASE/StarDive-linux-x86_64.AppImage"
  echo "    $OSS_BASE/$TAG/StarDive-linux-x86_64.AppImage"
fi
echo "    $OSS_BASE/stardive-update.json"
echo "    $OSS_BASE/stardive-update.json.sig"
echo "==> Official website mirror (when nginx /downloads/$PREFIX/ is active):"
echo "    https://www.starixs.com/downloads/$PREFIX/StarDive-macOS.dmg"
echo "    https://www.starixs.com/downloads/$PREFIX/stardive-update.json"
