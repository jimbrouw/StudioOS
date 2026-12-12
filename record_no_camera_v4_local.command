#!/bin/bash
# Thin HTTP shim delegating to StudioOS V4 StudioOrchestrator (:3060).
set -euo pipefail
V4_URL="${STUDIO_V4_URL:-http://127.0.0.1:3060}"
exec /usr/bin/curl -fsS --connect-timeout 5 --max-time 60 -X POST -H "Content-Type: application/json" -d '{"skipCameras":true}' "${V4_URL}/studio/record"
