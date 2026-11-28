#!/bin/bash
# Allow camera power-off only when live recording and camera media access are idle.

set -u

LOCK_FILE="/private/tmp/strict_studio_recording.lock"
FX30_STATUS="http://127.0.0.1:3030/record/status"
JUST_STATUS="http://127.0.0.1:3060/v4/status"
KASA_COMMAND="$HOME/Developer/build/kasa_plug_control/companion_kasa.command"

if ! /usr/bin/curl -fsS --max-time 5 "$FX30_STATUS" |
  /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); s=d.get("state") or {}; progress=(s.get("ingest_progress") or {}).get("status"); sys.exit(0 if not s.get("recording") and not s.get("record_action_running") and not s.get("ingest_running") and progress in (None,"idle","complete") else 1)'
then
  /bin/echo "CAMS OFF BLOCKED: FX30 recording or camera media access is active"
  exit 1
fi

if ! /usr/bin/curl -fsS --max-time 5 "$JUST_STATUS" |
  /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if not d.get("recording") else 1)'
then
  /bin/echo "CAMS OFF BLOCKED: Just In is recording"
  exit 1
fi

if [ ! -x "$KASA_COMMAND" ] || ! "$KASA_COMMAND" off cameras; then
  /bin/echo "CAMS OFF FAILED: Kasa did not confirm all camera plugs off"
  exit 1
fi
if [ -d "$LOCK_FILE" ]; then
  if ! /bin/rmdir "$LOCK_FILE"; then
    /bin/echo "CAMS OFF FAILED: cameras are off but the recording lock remains"
    exit 1
  fi
elif ! /bin/rm -f "$LOCK_FILE"; then
  /bin/echo "CAMS OFF FAILED: cameras are off but the recording lock remains"
  exit 1
fi
/bin/echo "CAMS OFF CONFIRMED"
