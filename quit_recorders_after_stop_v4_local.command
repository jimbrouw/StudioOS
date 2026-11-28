#!/bin/bash
# Quits Just In and OBS some time after a confirmed STOP, but only if nothing is
# recording and no new ARM or RECORD has started in the meantime.

set -u

DELAY_SECONDS="${1:-30}"
LOG_FILE="/private/tmp/strict_studio_stop_v4_local.log"
RUN_DIR="$HOME/Library/Application Support/StudioOS/Run"
JUST_STATUS="http://127.0.0.1:3060/v4/status"
OBS_STATE="http://127.0.0.1:8000/api/variable/obs/recording/value"

log() {
  /bin/echo "$(/bin/date -u '+%Y-%m-%dT%H:%M:%SZ') quit-after-stop: $1" >>"$LOG_FILE"
}

/bin/sleep "$DELAY_SECONDS"

if [ -e "$RUN_DIR/companion-arm-fx30.lock" ] || [ -e "$RUN_DIR/companion-arm-fx30.starting" ]; then
  log "skipped: a new ARM is in progress"
  exit 0
fi

if [ "$(/usr/bin/head -n 1 "$RUN_DIR/companion-arm-fx30.status" 2>/dev/null)" != "standby" ]; then
  log "skipped: ARM is no longer in standby"
  exit 0
fi

obs_state=""
just_recording=""
# The V4 service can be slow or unresponsive right after STOP while it queues
# post-record work, so retry before giving up.
for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
  obs_state="$(/usr/bin/curl -fsS --max-time 10 "$OBS_STATE" 2>/dev/null)"
  just_recording="$(/usr/bin/curl -fsS --max-time 10 "$JUST_STATUS" 2>/dev/null |
    /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); print(any(c.get("recording") for c in d.get("channels",[])))' 2>/dev/null)"
  [ "$obs_state" = "Stopped" ] && [ "$just_recording" = "False" ] && break
  /bin/sleep 5
done

if [ "$obs_state" != "Stopped" ] || [ "$just_recording" != "False" ]; then
  log "skipped: recording state not confirmed stopped (obs=$obs_state just_in_recording=$just_recording)"
  exit 0
fi

/usr/bin/osascript -e 'tell application "Just In Mac Lite NDI" to quit' >/dev/null 2>&1 || true
/usr/bin/osascript -e 'tell application "OBS" to quit' >/dev/null 2>&1 || true
log "quit sent to Just In and OBS"
