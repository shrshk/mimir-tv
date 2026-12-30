#!/usr/bin/env bash
# Build and sign ~/Applications/mimir-tv.app (mac/launcher.c), which runs the installed mimir-tv: macOS then keeps its
# permissions under that name and signature, across Python and mimir-tv updates.
# Needs Xcode's command line tools and a code signing identity (MIMIR_TV_SIGN_ID, else the first one found). A Mac
# without one: MIMIR_TV_SIGN_ID=- signs it for this Mac only (macOS asks for the permissions again after a rebuild).
set -euo pipefail
cd "$(dirname "$0")/.."
ID="${MIMIR_TV_SIGN_ID:-$(security find-identity -v -p codesigning | awk '/Developer ID Application|Apple Development/{print $2; exit}')}"
[ -n "$ID" ] || { echo "no code signing identity: set MIMIR_TV_SIGN_ID" >&2; exit 1; }
APP="$HOME/Applications/mimir-tv.app"
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
mkdir -p "$work/mimir-tv.app/Contents/MacOS" "$HOME/Applications"
cp mac/Info.plist "$work/mimir-tv.app/Contents/"
cc -O2 -Wall -Wextra -Werror -mmacosx-version-min=14.0 -o "$work/mimir-tv.app/Contents/MacOS/mimir-tv" mac/launcher.c
codesign --force --options runtime --sign "$ID" "$work/mimir-tv.app"
codesign --verify --strict "$work/mimir-tv.app"
[ ! -e "$APP" ] || mv "$APP" "$work/old.app"
mv "$work/mimir-tv.app" "$APP"
echo "built $APP"
