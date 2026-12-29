#!/usr/bin/env bash
# A new Mac: Jellyfin and mimir-tv, started at login, then setup in the browser. scripts/get.sh runs this; from a
# clone, run it yourself. Safe to run again: it keeps what is already set up. Needs Homebrew (https://brew.sh). It
# asks once before installing anything (the Setup page, /setup, shows the same list in the browser).
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
REPO=$(cd "$(dirname "$0")/.." && pwd)

command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh" >&2; exit 1; }
UV= JELLYFIN=
command -v uv >/dev/null || UV=1
[ -d /Applications/Jellyfin.app ] || JELLYFIN=1
if [ -n "$UV$JELLYFIN" ]; then
  echo "mimir-tv needs:"
  [ -z "$UV" ] || echo "  - uv, which runs mimir-tv"
  [ -z "$JELLYFIN" ] || echo "  - Jellyfin, the media server mimir-tv works with"
  read -r -p "Install? [y/N] " yes
  case "$yes" in y|Y|yes) ;; *) echo "Nothing installed. Run this again when ready." >&2; exit 1 ;; esac
fi
if [ -n "$UV" ]; then
  # Homebrew has no ready-made uv for Intel Macs and would build it from source; uv's own installer has one.
  if [ "$(uname -m)" = x86_64 ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  else
    brew install uv
  fi
fi
[ -z "$JELLYFIN" ] || brew install --cask jellyfin
# Jellyfin starts at login and now.
osascript -e 'tell application "System Events" to make login item at end with properties {path:"/Applications/Jellyfin.app", hidden:true}' >/dev/null 2>&1 || true
pgrep -qf "Jellyfin.app" || open -g /Applications/Jellyfin.app

"$REPO/scripts/install-mac.sh"
# The rest is in the browser: Jellyfin, your media, your apps, the TV and phones, one step at a time.
for _ in $(seq 30); do curl -fs -o /dev/null http://127.0.0.1:8723/setup && break; sleep 1; done
open "http://127.0.0.1:8723/setup"
