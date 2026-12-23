#!/usr/bin/env bash
# Build StarDive-<arch>.AppImage: the Linux client plus the brain on a
# standalone CPython, in one file. Builds only; never uploads or publishes.
#
#   clients/linux/packaging/build-appimage.sh [--no-pipewire]
#
# Native Linux x86_64 or aarch64. Needs: cargo (pinned toolchain), libpipewire-0.3-dev and
# clang (unless --no-pipewire), curl, sha256sum, tar, file. Every download is
# pinned and checked against its SHA-256 before use; the brain's Python
# dependencies are the exact pins in pyproject.toml, wheels only.
#
# Output: .scratch/appimage/StarDive-$(uname -m).AppImage
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
OUT="$ROOT/.scratch/appimage"
CACHE="$OUT/cache"
APPDIR="$OUT/StarDive.AppDir"
FEATURES="--features pipewire"
[ "${1:-}" = "--no-pipewire" ] && FEATURES=""

# The build runs Python and appimagetool locally. The runtime is part of the image.
arch=$(uname -m)
case "$(uname -s)-$arch" in
  Linux-x86_64)
    python_sha=6774c7f49ee21c1723f7ac91961a5bf9f3ee3ae6e4d82ff58bd358958b546461
    tool_sha=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
    runtime_sha=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
    ;;
  Linux-aarch64)
    python_sha=2e6b3576f96d5b8861e4c265ea6db3d19eb24027bbd6c22f044544989444b20b
    tool_sha=f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158
    runtime_sha=00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444
    ;;
  *)
    echo "build-appimage.sh needs Linux x86_64 or aarch64" >&2
    exit 2
    ;;
esac
image="$OUT/StarDive-$arch.AppImage"

# name|url|sha256
PYTHON="cpython-3.12.16+20261124-$arch-unknown-linux-gnu-install_only.tar.gz|https://github.com/astral-sh/python-build-standalone/releases/download/20261124/cpython-3.12.16%2B20261124-$arch-unknown-linux-gnu-install_only.tar.gz|$python_sha"
TOOL="appimagetool-1.9.1-$arch.AppImage|https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-$arch.AppImage|$tool_sha"
RUNTIME="runtime-20251108-$arch|https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-$arch|$runtime_sha"

fetch() { # spec -> prints the verified local path
  local name url sum
  IFS='|' read -r name url sum <<<"$1"
  mkdir -p "$CACHE"
  if [ ! -f "$CACHE/$name" ]; then
    curl --fail --location --proto '=https' --silent --show-error -o "$CACHE/$name.part" "$url"
    mv "$CACHE/$name.part" "$CACHE/$name"
  fi
  if ! echo "$sum  $CACHE/$name" | sha256sum --check --status; then
    echo "checksum mismatch for $name; deleting it" >&2
    rm -f "$CACHE/$name"
    exit 1
  fi
  echo "$CACHE/$name"
}

echo "1/6 client (release$( [ -n "$FEATURES" ] && echo ', pipewire'))"
# No build machine paths in the binary (panic locations, debug strings):
# the repo, the cargo home and the home directory are remapped. Whichever
# mapping wins for a path under both, neither real prefix stays.
CARGO_HOME_DIR=${CARGO_HOME:-$HOME/.cargo}
export RUSTFLAGS="--remap-path-prefix=$HOME=/build-home --remap-path-prefix=$CARGO_HOME_DIR=/cargo --remap-path-prefix=$ROOT=/freefall"
# Its own target dir: other RUSTFLAGS would rebuild the normal one.
export CARGO_TARGET_DIR="$OUT/target"
# shellcheck disable=SC2086
cargo build --locked --release --manifest-path "$ROOT/clients/Cargo.toml" -p freefall-linux $FEATURES

echo "2/6 AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/licenses/stardive"
install -m 0644 "$ROOT/LICENSE" "$ROOT/NOTICE.md" "$ROOT/LICENSES/Freefall-MIT.txt" "$APPDIR/usr/share/licenses/stardive/"
install -m 0755 "$CARGO_TARGET_DIR/release/stardive-linux" "$APPDIR/usr/bin/stardive-linux"
install -m 0755 "$ROOT/clients/linux/packaging/AppRun" "$APPDIR/AppRun"
install -m 0644 "$ROOT/clients/linux/packaging/stardive.desktop" "$APPDIR/com.starixs.StarDive.desktop"
install -m 0644 "$ROOT/clients/linux/packaging/stardive.svg" "$APPDIR/stardive.svg"
if [ -n "$FEATURES" ]; then
  # AppRun checks for the host's libpipewire before it starts the client
  # and prints the install command when it is missing.
  mkdir -p "$APPDIR/usr/share/stardive"
  : >"$APPDIR/usr/share/stardive/needs-libpipewire"
fi

echo "3/6 standalone CPython"
tar -xzf "$(fetch "$PYTHON")" -C "$APPDIR"   # extracts python/

echo "4/6 brain and its pinned dependencies (wheels only)"
"$APPDIR/python/bin/python3" -I -m pip install --disable-pip-version-check --no-cache-dir --no-compile \
  --only-binary ':all:' --no-binary stardive "$ROOT"
# Drop bytecode created during installation before compiling with portable paths.
find "$APPDIR/python" -name '__pycache__' -type d -prune -exec rm -rf {} +
# pip records where a local project came from (direct_url.json holds the
# checkout's file:// URL). Drop it, and its line in RECORD.
for f in "$APPDIR"/python/lib/python3*/site-packages/*.dist-info/direct_url.json; do
  [ -e "$f" ] || continue
  dist=$(dirname "$f")
  rm -f "$f"
  sed -i "\#^$(basename "$dist")/direct_url.json,#d" "$dist/RECORD"
done
SITE=$(echo "$APPDIR"/python/lib/python3*/site-packages)
"$APPDIR/python/bin/python3" -I -B "$ROOT/scripts/stage_edition.py" "$SITE/freefall"
# Byte-compile once here, as the DMG and the MSI do: the image is read-only,
# so without this every start would compile the brain again and keep nothing.
# unchecked-hash: valid whatever the file times are in the image. -s and -p:
# no build folder in the .pyc files. -B and -f: the modules compileall imports
# itself would otherwise be cached with full paths first and then skipped.
"$APPDIR/python/bin/python3" -I -B -m compileall -f -q -j 0 --invalidation-mode unchecked-hash \
  -s "$APPDIR/python" -p / "$APPDIR/python/lib"

echo "5/6 no build machine paths in what we ship"
OURS=("$APPDIR/usr" "$APPDIR/AppRun" "$APPDIR/com.starixs.StarDive.desktop" "$SITE/freefall" "$SITE"/stardive-*.dist-info)
HOME_PATTERN=$HOME
# "/root" is also the final component of the standard AT-SPI D-Bus
# object path. For that home, look for files beneath it.
if [ "$HOME_PATTERN" = /root ]; then
  HOME_PATTERN=/root/
fi
LEAKS=$(grep -rlF --binary-files=text -e "$HOME_PATTERN" -e "$ROOT" "${OURS[@]}" || true)
if [ "$HOME" = /root ] && [ -z "$LEAKS" ]; then
  # Also catch the directory itself at a path boundary, including in
  # NUL-delimited binary strings and file URLs.
  LEAKS=$(LC_ALL=C grep -rlE --binary-files=text \
    -e '(^|[^[:alnum:]_./-]|file://)/root($|[^[:alnum:]_./-])' "${OURS[@]}" || true)
fi
if [ -n "$LEAKS" ]; then
  echo "build machine paths found in:" >&2
  echo "$LEAKS" >&2
  exit 1
fi
echo "clean: no build machine paths in the client, the brain or its metadata"

echo "6/6 AppImage"
TOOL_PATH=$(fetch "$TOOL")
RUNTIME_PATH=$(fetch "$RUNTIME")
chmod +x "$TOOL_PATH"
# --appimage-extract-and-run: no FUSE needed on build machines.
ARCH="$arch" "$TOOL_PATH" --appimage-extract-and-run --runtime-file "$RUNTIME_PATH" --no-appstream \
  "$APPDIR" "$image"
sha256sum "$image"
echo "built $image (not published)"
