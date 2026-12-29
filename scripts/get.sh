#!/usr/bin/env bash
# A new Mac, one line in Terminal:
#   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/shrshk/mimir-tv/main/scripts/get.sh)"
# Homebrew when it is missing (its own installer: it asks first, and for the Mac's password), then mimir-tv's code in
# ~/mimir-tv (MIMIR_TV_DIR for another folder), then scripts/setup-mac.sh. Safe to run again: it updates.
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
DIR="${MIMIR_TV_DIR:-$HOME/mimir-tv}"

[ "$(uname -s)" = Darwin ] || { echo "mimir-tv's setup is for a Mac." >&2; exit 1; }
if ! command -v brew >/dev/null; then
  echo "First Homebrew, which installs the rest (https://brew.sh)."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
fi
# Homebrew's installer brings Apple's command line tools, and git with them.
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull --ff-only --quiet
elif [ -e "$DIR" ]; then
  echo "$DIR is there already and is not mimir-tv's code: move it, or set MIMIR_TV_DIR to another folder." >&2
  exit 1
else
  git clone --quiet https://github.com/shrshk/mimir-tv "$DIR"
fi
exec /bin/bash "$DIR/scripts/setup-mac.sh"
