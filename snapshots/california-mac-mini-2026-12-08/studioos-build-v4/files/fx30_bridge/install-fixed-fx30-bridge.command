#!/bin/bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME="/Applications/StudioOS.app/Contents/Resources/Services/FX30"
TARGET="$RUNTIME/fx30-bridge"
LAUNCHER="$RUNTIME/run-fx30-bridge"
PLIST="/Library/LaunchAgents/com.buildstudio.studioos.fx30-bridge.plist"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "Installing the tested StudioOS FX30 bridge fix."
[REDACTED sensitive line]

sudo ditto "$SOURCE_DIR/packaged-bridge-candidate" "$TARGET.new"
sudo chown -R root:wheel "$TARGET.new"
sudo chmod 755 "$TARGET.new/fx30-bridge"
sudo cp "$SOURCE_DIR/run-fx30-bridge-fixed" "$LAUNCHER.new"
sudo chown root:wheel "$LAUNCHER.new"
sudo chmod 755 "$LAUNCHER.new"

sudo mv "$TARGET" "$TARGET.backup-$STAMP"
sudo mv "$TARGET.new" "$TARGET"
sudo mv "$LAUNCHER" "$LAUNCHER.backup-$STAMP"
sudo mv "$LAUNCHER.new" "$LAUNCHER"

launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installation complete. Leave this window open and tell Copilot it is done."
read -r -p "Press Return to close."
