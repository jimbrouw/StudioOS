#!/bin/bash
# Thin HTTP shim delegating to StudioOS V4 StudioOrchestrator (:3060).
set -euo pipefail
exec /usr/bin/curl -fsS --connect-timeout 5 --max-time 60 -X POST -H "Content-Type: application/json" -d '{}' "http://127.0.0.1:3060/studio/cams-off"
