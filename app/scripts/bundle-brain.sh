#!/bin/sh
# Put a self-contained Python brain inside Freefall.app, so a downloaded app
# runs without a clone, uv or a system Python.
#
#   scripts/bundle-brain.sh [build/Freefall.app]
#
# Downloads a relocatable CPython from python-build-standalone (pinned
# version, checked against a pinned SHA-256), installs the pinned
# dependencies from requirements.lock (--require-hashes) and the brain
# itself into it, then trims tests and caches. The result lives in
# Freefall.app/Contents/Resources/brain; BrainLaunch prefers it over any venv.
#
# Signing: with FREEFALL_SIGN_ID set, every Mach-O file inside is signed with
# the hardened runtime and a secure timestamp (the Python binary with
# Resources/brain.entitlements). Run this before the app itself is signed:
# bundle.sh does that when FREEFALL_BUNDLE_BRAIN=1.
#
#   FREEFALL_BRAIN_ARCH=x86_64|arm64   default: this Mac's architecture
set -eu
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

APP="${1:-build/Freefall.app}"
[ -d "$APP/Contents" ] || { echo "error: $APP is not an app bundle (run scripts/bundle.sh first)" >&2; exit 1; }

# Pinned runtime. To update: pick a release on
# https://github.com/astral-sh/python-build-standalone/releases, copy both
# lines from its SHA256SUMS, and rebuild.
PBS_RELEASE="20261211"
PY_VERSION="3.12.16"
SHA_arm64="d23c2f686408b109ed02e3ad3aa23cbd7dcc2da2cc98b52a7992f1b368a74d97"
SHA_x86_64="d642d077d284f2cb95c9ddef23f186257f3383ea6a8d249c54cb4129f6f0a88e"

ARCH="${FREEFALL_BRAIN_ARCH:-$(uname -m)}"
case "$ARCH" in
  arm64|aarch64) TRIPLE="aarch64-apple-darwin"; SHA="$SHA_arm64" ;;
  x86_64) TRIPLE="x86_64-apple-darwin"; SHA="$SHA_x86_64" ;;
  *) echo "error: unknown architecture $ARCH" >&2; exit 1 ;;
esac
NAME="cpython-${PY_VERSION}+${PBS_RELEASE}-${TRIPLE}-install_only.tar.gz"
URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_RELEASE}/${NAME}"

CACHE="${FREEFALL_CACHE:-$HOME/Library/Caches/Freefall}"
mkdir -p "$CACHE"
TARBALL="$CACHE/$NAME"
if [ ! -f "$TARBALL" ] || [ "$(shasum -a 256 "$TARBALL" | cut -d' ' -f1)" != "$SHA" ]; then
  echo "==> download $NAME"
  curl -fsSL --retry 3 -o "$TARBALL.part" "$URL"
  mv "$TARBALL.part" "$TARBALL"
fi
GOT="$(shasum -a 256 "$TARBALL" | cut -d' ' -f1)"
[ "$GOT" = "$SHA" ] || { echo "error: $NAME checksum $GOT, expected $SHA" >&2; rm -f "$TARBALL"; exit 1; }

DEST="$APP/Contents/Resources/brain"
rm -rf "$DEST"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
tar -xzf "$TARBALL" -C "$WORK"
mv "$WORK/python" "$DEST"
PY="$DEST/bin/python3"

echo "==> brain dependencies (requirements.lock, hashes required)"
"$PY" -I -m pip install --quiet --disable-pip-version-check --no-warn-script-location \
  --require-hashes -r "$ROOT/requirements.lock"
# setuptools builds in the checkout and packs whatever an earlier build left
# in build/lib, including modules deleted since.
rm -rf "$ROOT/build/lib"
"$PY" -I -m pip install --quiet --disable-pip-version-check --no-warn-script-location --no-deps "$ROOT"
"$PY" -I -c 'import freefall.cli, freefall.server' || { echo "error: the bundled brain does not import" >&2; exit 1; }

# pip writes this machine's build path into the script's first line, which
# does not exist where the app is installed.
cat > "$DEST/bin/freefall" <<'SH'
#!/bin/sh
f="$0"
while [ -L "$f" ]; do  # run through a link, such as /usr/local/bin/freefall
  l="$(readlink "$f")"
  case "$l" in /*) f="$l" ;; *) f="$(dirname "$f")/$l" ;; esac
done
exec "$(dirname "$f")/python3" -I -m freefall.cli "$@"
SH

echo "==> trim"
SITE="$("$PY" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
"$PY" -I -m pip uninstall --quiet --yes pip >/dev/null 2>&1 || true
STDLIB="$(dirname "$SITE")"
rm -rf "$STDLIB/test" "$STDLIB/idlelib" "$STDLIB/tkinter" "$STDLIB/turtledemo" "$STDLIB/ensurepip" \
       "$DEST/lib/tcl"* "$DEST/lib/tk"* "$DEST/lib/itcl"* "$DEST/lib/thread"* "$DEST/include" "$DEST/share"
find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$SITE" -type d \( -name tests -o -name test \) -prune -exec rm -rf {} +
# Byte-compile once so the first launch does not write into the signed bundle.
"$PY" -I -m compileall -q -j 0 "$DEST/lib" >/dev/null || true

if [ -n "${FREEFALL_SIGN_ID:-}" ]; then
  echo "==> sign the brain's binaries"
  find "$DEST" -type f \( -name '*.so' -o -name '*.dylib' -o -perm -u+x \) | while read -r f; do
    if file -b "$f" | grep -q 'Mach-O'; then
      codesign --force --options runtime "${FREEFALL_SIGN_TIMESTAMP:---timestamp}" --sign "$FREEFALL_SIGN_ID" "$f"
    fi
  done
  codesign --force --options runtime "${FREEFALL_SIGN_TIMESTAMP:---timestamp}" --entitlements Resources/brain.entitlements \
    --sign "$FREEFALL_SIGN_ID" "$DEST/bin/python${PY_VERSION%.*}"
fi
echo "==> bundled Python $PY_VERSION ($ARCH) brain in $DEST ($(du -sh "$DEST" | cut -f1))"
