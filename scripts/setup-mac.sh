#!/usr/bin/env bash
# A new Mac: Jellyfin and mimir-tv, started at login, then setup in the browser. scripts/get.sh runs this; from a
# clone, run it yourself. Safe to run again: it keeps what is already set up. Needs Homebrew (https://brew.sh), except
# on an Intel Mac, which Homebrew no longer supports: uv and Jellyfin come from their own sites there. It asks once
# before installing anything (the Setup page, /setup, shows the same list in the browser).
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
REPO=$(cd "$(dirname "$0")/.." && pwd)

[ "$(uname -m)" = x86_64 ] && INTEL=1 || INTEL=
[ -n "$INTEL" ] || command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh" >&2; exit 1; }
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
  if [ -n "$INTEL" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  else
    brew install uv
  fi
fi
# Jellyfin's own download for Intel Macs, copied in only when macOS accepts its signature.
jellyfin_intel() {
  local site=https://repo.jellyfin.org/files/server/macos/latest-stable/amd64/ tmp dmg ok=
  tmp=$(mktemp -d)
  dmg=$(curl -fsSL "$site" | grep -oE 'jellyfin_[0-9.]+-amd64\.dmg' | head -1)
  [ -n "$dmg" ] || { echo "No Jellyfin download found at $site" >&2; return 1; }
  echo "Downloading Jellyfin ($dmg)"
  curl -fL --progress-bar -o "$tmp/jellyfin.dmg" "$site$dmg"
  hdiutil attach -quiet -nobrowse -readonly -mountpoint "$tmp/disk" "$tmp/jellyfin.dmg"
  if spctl --assess --type execute "$tmp/disk/Jellyfin.app"; then
    ditto "$tmp/disk/Jellyfin.app" /Applications/Jellyfin.app && ok=1
  fi
  hdiutil detach -quiet "$tmp/disk" || true
  rm -f "$tmp/jellyfin.dmg"
  [ -n "$ok" ] || { echo "Jellyfin was not installed: macOS did not accept the download, or it could not be copied." >&2; return 1; }
}
if [ -n "$JELLYFIN" ]; then
  if [ -n "$INTEL" ]; then jellyfin_intel; else brew install --cask jellyfin; fi
fi
# Jellyfin starts at login and now. A launch agent, not a login item: macOS asks for a permission to make those, and
# without it Jellyfin would not come back after a restart.
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$HOME/Library/LaunchAgents/dev.mimir-tv.jellyfin.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>dev.mimir-tv.jellyfin</string>
  <key>ProgramArguments</key><array><string>/usr/bin/open</string><string>-g</string><string>/Applications/Jellyfin.app</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
pgrep -qf "Jellyfin.app" || open -g /Applications/Jellyfin.app

/bin/bash "$REPO/scripts/install-mac.sh"
# The rest is in the browser: Jellyfin, your media, your apps, the TV and phones, one step at a time.
for _ in $(seq 60); do
  if curl -fs -o /dev/null http://127.0.0.1:8723/setup; then
    echo "mimir-tv is running: http://127.0.0.1:8723/setup"
    open "http://127.0.0.1:8723/setup"
    exit 0
  fi
  sleep 1
done
echo "mimir-tv did not start. The last lines of ~/Library/Logs/mimir-tv.log:" >&2
tail -5 "$HOME/Library/Logs/mimir-tv.log" >&2 || true
exit 1
