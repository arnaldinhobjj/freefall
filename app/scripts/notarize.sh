#!/bin/sh
# Notarize and staple a signed .dmg (or a zipped .app) with an App Store
# Connect API key. Nothing here runs unless you call it.
#
#   NOTARY_KEY_PATH=AuthKey_ABC123.p8 NOTARY_KEY_ID=ABC123 NOTARY_ISSUER=<uuid> \
#     scripts/notarize.sh build/Freefall-1.2.3.dmg
#
# Make the key at appstoreconnect.apple.com > Users and Access > Integrations >
# App Store Connect API (role: Developer). The release workflow passes the
# same values from repository secrets.
set -eu
FILE="$1"
: "${NOTARY_KEY_PATH:?set NOTARY_KEY_PATH to the .p8 key file}"
: "${NOTARY_KEY_ID:?set NOTARY_KEY_ID}"
: "${NOTARY_ISSUER:?set NOTARY_ISSUER (issuer id)}"
echo "==> notarize $FILE (waits for Apple, usually a few minutes)"
OUT="$(xcrun notarytool submit "$FILE" --key "$NOTARY_KEY_PATH" --key-id "$NOTARY_KEY_ID" \
  --issuer "$NOTARY_ISSUER" --wait --output-format json)" || echo "notarytool failed (exit $?)" >&2
echo "$OUT"
# One field of the answer; empty when notarytool printed no JSON.
field() {
  printf '%s' "$OUT" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1]) or "")' "$1" 2>/dev/null || true
}
STATUS="$(field status)"
if [ "$STATUS" != "Accepted" ]; then
  ID="$(field id)"
  [ -n "$ID" ] && xcrun notarytool log "$ID" --key "$NOTARY_KEY_PATH" --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER" || true
  echo "error: notarization ${STATUS:-failed}" >&2
  exit 1
fi
xcrun stapler staple "$FILE"
xcrun stapler validate "$FILE"
case "$FILE" in
  *.dmg) spctl --assess --type open --context context:primary-signature -v "$FILE" ;;
esac
echo "==> notarized and stapled $FILE"
