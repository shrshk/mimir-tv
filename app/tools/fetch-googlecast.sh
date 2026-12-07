#!/bin/bash
# Google's Cast SDK (dynamic framework) into ios/modules, where the Apple build links and embeds it. Not in git
# (29 MB): run this once per checkout. Version and checksum as in Google's own Swift package (google-cast-ios-sdk).
set -euo pipefail
VERSION=4.8.6
SHA256=55f6c21291a1315c68063f07e7d76225564bff70f2fd38caad135c71d66eb310
cd "$(dirname "$0")/.."
[ -d ios/modules/GoogleCast.xcframework ] && { echo "already there"; exit 0; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL -o "$tmp/cast.zip" "https://dl.google.com/dl/chromecast/sdk/ios/GoogleCastSDK-ios-${VERSION}_dynamic.zip"
echo "$SHA256  $tmp/cast.zip" | shasum -a 256 -c -
unzip -q "$tmp/cast.zip" -d "$tmp/x"
mv "$(find "$tmp/x" -name GoogleCast.xcframework -type d | head -1)" ios/modules/
echo "GoogleCast $VERSION in ios/modules"
