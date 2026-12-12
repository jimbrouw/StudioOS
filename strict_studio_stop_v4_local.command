#!/bin/bash
# Thin HTTP shim delegating to StudioOS V4 StudioOrchestrator (:3060).
set -euo pipefail

V4_URL="${STUDIO_V4_URL:-http://127.0.0.1:3060}"
DEFER_UPLOAD="${DEFER_UPLOAD:-false}"

for arg in "$@"; do
  case "$arg" in
    --no-upload|--defer-upload)
      DEFER_UPLOAD=true
      ;;
    *)
      echo "STOP BLOCKED: UNKNOWN OPTION: $arg" >&2
      exit 1
      ;;
  esac
done

case "$DEFER_UPLOAD" in
  true|TRUE|1|yes|YES)
    PAYLOAD='{"deferUpload":true}'
    ;;
  false|FALSE|0|no|NO|"")
    PAYLOAD='{}'
    ;;
  *)
    echo "STOP BLOCKED: INVALID DEFER_UPLOAD VALUE: $DEFER_UPLOAD" >&2
    exit 1
    ;;
esac

exec /usr/bin/curl -fsS --connect-timeout 5 --max-time 60 -X POST \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD" \
  "${V4_URL}/studio/stop"
