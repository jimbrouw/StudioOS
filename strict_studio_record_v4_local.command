#!/bin/bash
# Guarded entry point for the visible RECORD Companion button.
# Recording is kept separate from ARM. RECORD performs a fast live preflight;
# the V4 start endpoint then enforces storage, capacity, post-record readiness,
# and all requested Just In channels before any independent recorder is sent.

set -u

LOCK_COMMAND="/Users/podcaststudio/Developer/StudioOS-Build-V4/studio_recording_lock.command"
MODE_FILE="/Users/podcaststudio/Developer/StudioOS-Build-V4/.studio_record_mode"
ZOWIE_GUARD="/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge/zowie_guard.py"
ZOWIE_CONFIG="/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge/config.json"
ZOWIE_STATUS="/Users/podcaststudio/Developer/StudioOS-Build-V4/zowie_main_stream_status.py"
JUST_START="http://127.0.0.1:3060/v4/record/start"
JUST_STOP="http://127.0.0.1:3060/v4/record/stop"
COMPANION_RECORD_STRICT="http://127.0.0.1:8000/api/location/4/1/2"
# This off-surface Companion button contains OBS and RØDECaster MIDI only.
# Do not point it at 4/1/3: that visible control is the manual RØDE archive.
COMPANION_RECORD_NDI_TEST="http://127.0.0.1:8000/api/location/4/1/6"
NOTIFY_COMMAND="/Users/podcaststudio/Developer/StudioOS-Build-V4/studio_notification.command"
LOG_FILE="/private/tmp/strict_studio_record_v4_local.log"
STOP_SENT="/private/tmp/strict_studio_stop_v4_local.sent"
ARM_RUN_LOCK="$HOME/Library/Application Support/StudioOS/Run/companion-arm-fx30.lock"
ARM_STARTING_FILE="$HOME/Library/Application Support/StudioOS/Run/companion-arm-fx30.starting"
ARM_WAIT_SECONDS=360

log() {
  /bin/echo "$(/bin/date -u '+%Y-%m-%dT%H:%M:%SZ') $*" >>"$LOG_FILE"
}

port_ready() {
  /usr/bin/nc -z 127.0.0.1 "$1" >/dev/null 2>&1
}

block_record() {
  log "FAST PREFLIGHT BLOCKED: $1"
  /bin/bash "$NOTIFY_COMMAND" "record-fast-preflight-failed" "Studio RECORD blocked" \
    "$1. Press ARM, resolve the red item, then press RECORD once." >/dev/null 2>&1 || true
  /bin/echo "RECORD BLOCKED"
  exit 1
}

COMPANION_RECORD="$COMPANION_RECORD_STRICT"
COMPANION_ROUTE_LABEL="4/1/2 (FX30, OBS, and RØDECaster CC17)"
if [ -f "$MODE_FILE" ] &&
  [ "$(/bin/cat "$MODE_FILE" 2>/dev/null)" = "ndi-test" ]
then
  COMPANION_RECORD="$COMPANION_RECORD_NDI_TEST"
  COMPANION_ROUTE_LABEL="4/1/6 (NO CAMERA: OBS and RØDECaster CC17 only)"
fi

log "RECORD request received; fast preflight started"

if [ -d "$ARM_RUN_LOCK" ] || [ -e "$ARM_STARTING_FILE" ]; then
  log "RECORD is waiting for ARM to finish."
  /bin/bash "$NOTIFY_COMMAND" "record-while-arm-running" "RECORD is waiting for ARM" \
    "ARM is still checking. RECORD will continue automatically when ARM finishes." >/dev/null 2>&1 || true
  elapsed=0
  while { [ -d "$ARM_RUN_LOCK" ] || [ -e "$ARM_STARTING_FILE" ]; } && [ "$elapsed" -lt "$ARM_WAIT_SECONDS" ]; do
    /bin/sleep 2
    elapsed=$((elapsed + 2))
  done
  if [ -d "$ARM_RUN_LOCK" ] || [ -e "$ARM_STARTING_FILE" ]; then
    log "WARNING: ARM did not finish within ${ARM_WAIT_SECONDS}s. RECORD is continuing with its own live checks."
    /bin/bash "$NOTIFY_COMMAND" "record-arm-wait-expired" "ARM is taking longer than expected" \
      "RECORD is continuing with its own live checks. It will start only if those checks pass." >/dev/null 2>&1 || true
  else
    log "ARM finished after ${elapsed}s. RECORD is continuing with its own live checks."
  fi
fi

port_ready 3060 || block_record "Just In V4 bridge is offline"
if ! port_ready 4455; then
  log "WARNING: OBS websocket is offline; continuing without OBS"
fi

rodecaster_ready() {
  if /usr/bin/curl -fsS --max-time 2 "http://127.0.0.1:3060/v4/audio/levels" 2>/dev/null |
    /usr/bin/python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("device_found") else 1)' 2>/dev/null
  then
    return 0
  fi
  /usr/sbin/system_profiler SPAudioDataType -detailLevel mini 2>/dev/null |
    /usr/bin/grep -q "RODECaster Pro II"
}

if ! rodecaster_ready; then
  block_record "RØDECaster Pro II is not detected"
fi

if [ "$COMPANION_RECORD" = "$COMPANION_RECORD_STRICT" ]; then
  port_ready 3030 || block_record "FX30 bridge is offline"
  if ! /usr/bin/curl -sS --max-time 120 -X POST http://127.0.0.1:3030/record/warm |
    /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("cameraResults") or []; sys.exit(0 if d.get("ok") and r and all(x.get("ok") and x.get("warmConnection") for x in r) else 1)' 2>/dev/null
  then
    block_record "physical FX30 Sony control connection is not ready"
  fi

  log "Checking Zowie Main Streams are 4K before RECORD."
  /bin/bash "$NOTIFY_COMMAND" "record-zowie-check" "Studio RECORD is waiting" \
    "Checking each Zowie Main Stream is 4K. RECORD will remain blocked if manual correction is needed." >/dev/null 2>&1 || true
  zowie_result=""
  if zowie_result="$(/usr/bin/python3 "$ZOWIE_STATUS" --check --config "$ZOWIE_CONFIG" 2>&1)"; then
    log "$zowie_result"
  else
    block_record "Zowie Main Stream is not confirmed at 4K: $zowie_result. Open the affected Zowie web page, set Main Stream to 3840x2160, save it, then press RECORD again"
  fi
fi

log "Fast device preflight passed"

# Start and verify Just In/NDI before dispatching any independent recorder
# actions. Companion runs every action in a button concurrently, even when an
# earlier HTTP action fails, so leaving this request inside the hidden button
# can start the RØDECaster alone after a capacity 409.
just_start_response=""
if ! just_start_response="$(/usr/bin/curl -fsS --max-time 30 -X POST "$JUST_START" 2>&1)"; then
  # A timeout can leave the start outcome unknown. Ask V4 to stop its owned
  # channels before returning; this does not dispatch Sony, OBS, or MIDI.
  /usr/bin/curl -fsS --max-time 20 -X POST "$JUST_STOP" >/dev/null 2>&1 || true
  /bin/bash "$NOTIFY_COMMAND" "record-guard-failed" "Studio RECORD blocked" \
    "Just In/NDI did not confirm start. Sony, OBS, and RØDECaster were not sent a start command." >/dev/null 2>&1 || true
  /bin/echo "RECORD BLOCKED: JUST IN/NDI DID NOT START"
  exit 1
fi

log "Just In/NDI start confirmed"
log "Dispatching Companion $COMPANION_ROUTE_LABEL"

"$LOCK_COMMAND" start >/dev/null
/bin/rmdir "$STOP_SENT" 2>/dev/null || true

if ! /usr/bin/curl -fsS --max-time 5 -X POST "$COMPANION_RECORD/down" >/dev/null; then
  /usr/bin/curl -fsS --max-time 20 -X POST "$JUST_STOP" >/dev/null 2>&1 || true
  "$LOCK_COMMAND" clear >/dev/null 2>&1 || true
  /bin/bash "$NOTIFY_COMMAND" "record-dispatch-failed" "Studio RECORD not sent" \
    "Companion did not accept the RECORD press. Nothing is confirmed recording." >/dev/null 2>&1 || true
  /bin/echo "RECORD FAILED"
  exit 1
fi

log "Companion start dispatched through $COMPANION_ROUTE_LABEL"

/bin/sleep 1
if ! /usr/bin/curl -fsS --max-time 5 -X POST "$COMPANION_RECORD/up" >/dev/null; then
  /bin/bash "$NOTIFY_COMMAND" "record-release-failed" "Studio RECORD needs checking" \
    "The RECORD press was sent, but its release failed. Check the recorders." >/dev/null 2>&1 || true
  /bin/echo "RECORD RELEASE WARNING"
  exit 1
fi

/bin/echo "RECORD SENT"
