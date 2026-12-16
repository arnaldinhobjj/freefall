#!/bin/sh
# Package build/Freefall.app into a drag-to-Applications disk image.
#
#   scripts/make-dmg.sh [VERSION]      writes build/Freefall-VERSION.dmg
#
# With FREEFALL_SIGN_ID set the image itself is signed too (notarize it with
# scripts/notarize.sh afterwards).
set -eu
cd "$(dirname "$0")/.."
VERSION="${1:-$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' build/Freefall.app/Contents/Info.plist)}"
DMG="build/Freefall-$VERSION.dmg"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
ditto build/Freefall.app "$STAGE/Freefall.app"
ln -s /Applications "$STAGE/Applications"
rm -f "$DMG"
hdiutil create -quiet -volname "Freefall $VERSION" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "$DMG"
if [ -n "${FREEFALL_SIGN_ID:-}" ]; then
  codesign --force --timestamp --sign "$FREEFALL_SIGN_ID" "$DMG"
fi
echo "==> $DMG ($(du -h "$DMG" | cut -f1))"
