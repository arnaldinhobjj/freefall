#!/bin/sh
# Build Freefall.app and FixtureApp.app into app/build/.
#
#   scripts/bundle.sh                  release build, ad-hoc signature
#   FREEFALL_CONFIG=debug scripts/bundle.sh debug build (faster, smaller disk use)
#   FREEFALL_SIGN_ID="Developer ID Application: Name (TEAMID)" scripts/bundle.sh
#                                      Developer ID signature with hardened runtime
#                                      and a secure timestamp (ready to notarize)
#   FREEFALL_LOCAL_SIGN=1 scripts/bundle.sh
#                                      stable self-signed identity from
#                                      local-identity.sh, so macOS keeps the app's
#                                      privacy permissions across rebuilds (this Mac only)
#
# Release builds (the release workflow sets these; all optional):
#   FREEFALL_VERSION=1.2.3 FREEFALL_BUILD=45   version in Info.plist
#   FREEFALL_BUNDLE_BRAIN=1                    put a self-contained Python brain in the
#                                              app (scripts/bundle-brain.sh)
#   FREEFALL_SPARKLE=1                         build with Sparkle and embed it (updates);
#   FREEFALL_SPARKLE_PUBLIC_KEY=...            the EdDSA public key for update signatures
#
# Notarization is a separate step (scripts/notarize.sh); this script never
# uploads anything.
set -eu
cd "$(dirname "$0")/.."

CONFIG="${FREEFALL_CONFIG:-release}"
SIGN_ID="${FREEFALL_SIGN_ID:-}"
OUT="build"
# A secure timestamp needs a certificate Apple's timestamp server accepts; a local one has none.
TIMESTAMP="--timestamp"
SIGN_KC=""
if [ -z "$SIGN_ID" ] && [ "${FREEFALL_LOCAL_SIGN:-0}" = 1 ]; then
  SIGN_ID="$(scripts/local-identity.sh)"
  TIMESTAMP="--timestamp=none"
  SIGN_KC="$HOME/Library/Keychains/freefall-signing.keychain-db"
  # codesign only finds identities on the user's keychain search list, so add
  # the signing keychain while this script runs and put the list back after.
  # One path per line, already quoted: joined, or eval would run line 2 as a command.
  OLD_KCS="$(security list-keychains -d user | tr '\n' ' ')"
  trap 'eval "security list-keychains -d user -s $OLD_KCS"' EXIT
  eval "security list-keychains -d user -s $OLD_KCS \"\$SIGN_KC\""
fi

sign() {
  if [ -n "$SIGN_KC" ]; then codesign --keychain "$SIGN_KC" "$@"; else codesign "$@"; fi
}

if [ "${FREEFALL_SPARKLE:-0}" = 1 ]; then export FREEFALL_SPARKLE; fi  # Package.swift adds Sparkle
echo "==> swift build -c $CONFIG (FreefallApp, FixtureApp, freefall-client)"
swift build -c "$CONFIG" --product FreefallApp
swift build -c "$CONFIG" --product FixtureApp
swift build -c "$CONFIG" --product freefall-client
BIN="$(swift build -c "$CONFIG" --show-bin-path)"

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
  printf 'APPL????' > "$app/Contents/PkgInfo"
  if [ "$name" = Freefall ]; then prepare_freefall "$app"; fi
  if [ -n "$SIGN_ID" ]; then
    sign --force --options runtime "$TIMESTAMP" --entitlements "$ents" --sign "$SIGN_ID" "$app"
  else
    codesign --force --options runtime --entitlements "$ents" --sign - "$app"
  fi
  codesign --verify --strict "$app"
  echo "    built $app ($(codesign -dv "$app" 2>&1 | grep -E '^(Identifier|Signature)' | tr '\n' ' '))"
}

# Version, bundled brain and Sparkle: everything inside Freefall.app that
# must exist before the app's own signature seals it.
prepare_freefall() {
  app="$1"
  plist="$app/Contents/Info.plist"
  if [ -n "${FREEFALL_VERSION:-}" ]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $FREEFALL_VERSION" "$plist"
  fi
  if [ -n "${FREEFALL_BUILD:-}" ]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $FREEFALL_BUILD" "$plist"
  fi
  if [ "${FREEFALL_SPARKLE:-0}" = 1 ]; then
    fw="$BIN/Sparkle.framework"
    [ -d "$fw" ] || { echo "error: FREEFALL_SPARKLE=1 but $fw was not built" >&2; exit 1; }
    mkdir -p "$app/Contents/Frameworks"
    ditto "$fw" "$app/Contents/Frameworks/Sparkle.framework"
    install_name_tool -add_rpath "@executable_path/../Frameworks" "$app/Contents/MacOS/Freefall" 2>/dev/null || true
    if [ -n "${FREEFALL_SPARKLE_PUBLIC_KEY:-}" ]; then
      /usr/libexec/PlistBuddy -c "Add :SUPublicEDKey string $FREEFALL_SPARKLE_PUBLIC_KEY" "$plist"
    fi
    if [ -n "$SIGN_ID" ]; then
      # Inside out: Sparkle's helpers, then the framework (Sparkle's documented order).
      s="$app/Contents/Frameworks/Sparkle.framework/Versions/B"
      for c in "$s/XPCServices/Installer.xpc" "$s/XPCServices/Downloader.xpc" "$s/Autoupdate" "$s/Updater.app"; do
        [ -e "$c" ] && sign --force --options runtime "$TIMESTAMP" --sign "$SIGN_ID" "$c"
      done
      sign --force --options runtime "$TIMESTAMP" --sign "$SIGN_ID" "$app/Contents/Frameworks/Sparkle.framework"
    fi
  fi
  if [ "${FREEFALL_BUNDLE_BRAIN:-0}" = 1 ]; then
    # Only a Developer ID signs the brain's binaries (it reads FREEFALL_SIGN_ID).
    # The local identity has no Team ID, so a hardened Python signed with it
    # could not load its own libraries; they keep their ad-hoc signatures.
    scripts/bundle-brain.sh "$app"
  fi
}

mkdir -p "$OUT"
make_app "Freefall" FreefallApp Resources/Freefall-Info.plist Resources/Freefall.entitlements Resources/AppIcon.icns
make_app "FixtureApp" FixtureApp Resources/FixtureApp-Info.plist Resources/FixtureApp.entitlements
# Headless client next to the apps, same signature.
cp "$BIN/freefall-client" "$OUT/freefall-client"
if [ -n "$SIGN_ID" ]; then
  sign --force --options runtime "$TIMESTAMP" --sign "$SIGN_ID" "$OUT/freefall-client"
else
  codesign --force --options runtime --sign - "$OUT/freefall-client"
fi

plutil -lint "$OUT/Freefall.app/Contents/Info.plist" "$OUT/FixtureApp.app/Contents/Info.plist" >/dev/null
echo "==> done: $OUT/Freefall.app $OUT/FixtureApp.app $OUT/freefall-client"
if [ -z "$SIGN_ID" ]; then
  echo "    ad-hoc signed; set FREEFALL_SIGN_ID to sign with a Developer ID (then notarize with xcrun notarytool)"
  echo "    rebuilding drops macOS permissions; FREEFALL_LOCAL_SIGN=1 (make app-stable) keeps them"
fi
