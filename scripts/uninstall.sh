#!/usr/bin/env bash
# Remove Freefall from this Mac: the app, its support files, caches and
# preferences, its Keychain items, its privacy permissions and the CLI links.
#
#   scripts/uninstall.sh             ask once, then remove everything listed
#   scripts/uninstall.sh --dry-run   only print what would be removed
#   scripts/uninstall.sh --yes       do not ask
#   scripts/uninstall.sh --keep-data keep ~/.freefall (run logs, created-paths list)
#
# The repository checkout and its .venv are left alone: delete the folder
# yourself if you cloned it only for Freefall.
set -euo pipefail
# Written for the bash 3.2 that macOS ships: empty arrays are expanded with
# ${a[@]+"${a[@]}"} so set -u does not fail on them.

BUNDLE_ID="ai.freefall.app"
KEYCHAIN_SERVICE="${FREEFALL_KEYCHAIN_SERVICE:-$BUNDLE_ID}"
DRY=0 YES=0 KEEP_DATA=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --yes|-y) YES=1 ;;
    --keep-data) KEEP_DATA=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

paths=(
  "/Applications/Freefall.app"
  "$HOME/Applications/Freefall.app"
  "$HOME/Library/Application Support/Freefall"
  "$HOME/Library/Caches/$BUNDLE_ID"
  "$HOME/Library/HTTPStorages/$BUNDLE_ID"
  "$HOME/Library/Saved Application State/$BUNDLE_ID.savedState"
  "$HOME/Library/Preferences/$BUNDLE_ID.plist"
  "$HOME/Library/Logs/Freefall"
  "$HOME/Library/Keychains/freefall-signing.keychain-db"
)
[ "$KEEP_DATA" = 1 ] || paths+=("$HOME/.freefall")
# CLI links only when they are symlinks (a real file there is not ours).
links=()
for l in /usr/local/bin/freefall /opt/homebrew/bin/freefall "$HOME/.local/bin/freefall"; do
  [ -L "$l" ] && links+=("$l")
done

found=()
for p in "${paths[@]}"; do [ -e "$p" ] && found+=("$p"); done

echo "Freefall uninstall"
if [ ${#found[@]} -eq 0 ] && [ ${#links[@]} -eq 0 ]; then
  echo "  no Freefall files found"
else
  for p in ${found[@]+"${found[@]}"} ${links[@]+"${links[@]}"}; do echo "  remove $p"; done
fi
echo "  remove Keychain items for service $KEYCHAIN_SERVICE"
echo "  reset Screen Recording, Accessibility, Input Monitoring and Microphone permissions for $BUNDLE_ID"
[ "$KEEP_DATA" = 1 ] && echo "  keep ~/.freefall (--keep-data)"

if [ "$DRY" = 1 ]; then
  echo "dry run: nothing removed"
  exit 0
fi
if [ "$YES" != 1 ]; then
  read -r -p "Remove all of this? [y/N] " answer
  case "$answer" in y|Y|yes|YES) ;; *) echo "nothing removed"; exit 1 ;; esac
fi

osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
pkill -x Freefall >/dev/null 2>&1 || true

for p in ${found[@]+"${found[@]}"}; do
  case "$p" in
    "$HOME/Library/Keychains/"*) security delete-keychain "$p" >/dev/null 2>&1 || rm -f -- "$p" ;;
    *) rm -r -f -- "$p" ;;
  esac
done
for l in ${links[@]+"${links[@]}"}; do rm -f -- "$l"; done

if command -v security >/dev/null 2>&1; then
  n=0
  while security delete-generic-password -s "$KEYCHAIN_SERVICE" >/dev/null 2>&1; do
    n=$((n + 1)); [ "$n" -lt 100 ] || break
  done
  echo "removed $n Keychain item(s)"
fi
if command -v defaults >/dev/null 2>&1; then
  defaults delete "$BUNDLE_ID" >/dev/null 2>&1 || true
fi
if command -v tccutil >/dev/null 2>&1; then
  for service in ScreenCapture Accessibility ListenEvent Microphone; do
    tccutil reset "$service" "$BUNDLE_ID" >/dev/null 2>&1 || true
  done
fi
echo "done. The Python package stays where you installed it: run 'uv tool uninstall freefall' or 'pip uninstall freefall' if you want it gone."
