#!/bin/bash
set -euo pipefail

BRIDGE_DIR="/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge"

cd "$BRIDGE_DIR"
export DYLD_LIBRARY_PATH="$BRIDGE_DIR${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
exec /usr/bin/python3 bridge.py \
	--background-service \
	--config "$BRIDGE_DIR/config.json"
