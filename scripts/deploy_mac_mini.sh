#!/bin/bash
# Safe, atomic, rollback-ready deployment script for StudioOS V4 Service
# on the California Mac Mini.
#
# Guardrails enforced:
# - Never modifies live StudioOS-Build-V4 working tree (uses an isolated git worktree)
# - Aborts if V4 is actively recording or running post-record work
# - Runs the full V4 unit test suite before touching the installed bundle
# - Preserves a timestamped rollback copy of the previous V4 bundle
# - Reloads via launchctl bootout + bootstrap (never kickstart -k)
# - Verifies /v4/status and /v4/audio/levels after reload
#
# Usage:
#   ./scripts/deploy_mac_mini.sh [git-ref]
# Example:
#   ./scripts/deploy_mac_mini.sh origin/feature/phase2-modernization

set -euo pipefail

GIT_REF="${1:-HEAD}"
REPO_DIR="${STUDIOOS_REPO_DIR:-/Users/podcaststudio/Developer/StudioOS-Build-V4}"
INSTALL_DIR="${STUDIOOS_V4_INSTALL_DIR:-/Users/podcaststudio/Applications}"
APP_NAME="StudioOS V4 Service.app"
INSTALLED_APP="$INSTALL_DIR/$APP_NAME"
PLIST_PATH="${STUDIOOS_V4_PLIST:-$HOME/Library/LaunchAgents/com.buildstudio.studioos.v4-obs-stems.plist}"
BACKUP_ROOT="${STUDIOOS_BACKUP_ROOT:-$HOME/StudioOS-backups}"
PYINSTALLER_PYTHON="${STUDIOOS_PYINSTALLER_PYTHON:-}"
V4_STATUS_URL="${STUDIOOS_V4_STATUS_URL:-http://127.0.0.1:3060/v4/status}"
V4_LEVELS_URL="${STUDIOOS_V4_LEVELS_URL:-http://127.0.0.1:3060/v4/audio/levels?monitor=1}"
STAMP="$(date +%Y%m%d%H%M%S)"
WORKTREE_DIR="/tmp/studioos-deploy-worktree-$STAMP"

log() {
  printf '[deploy %s] %s\n' "$(date '+%H:%M:%S')" "$*"
}

cleanup() {
  if [ -d "$WORKTREE_DIR" ]; then
    git -C "$REPO_DIR" worktree remove --force "$WORKTREE_DIR" >/dev/null 2>&1 || rm -rf "$WORKTREE_DIR"
  fi
}
trap cleanup EXIT

find_pyinstaller_python() {
  if [ -n "$PYINSTALLER_PYTHON" ] && [ -x "$PYINSTALLER_PYTHON" ]; then
    printf '%s\n' "$PYINSTALLER_PYTHON"
    return 0
  fi
  for candidate in \
    "$HOME/Developer/StudioOS-Build-V4/.venv/bin/python" \
    "$HOME/.venv/bin/python" \
    "/opt/homebrew/bin/python3" \
    "/usr/local/bin/python3" \
    "/usr/bin/python3"; do
    if [ -x "$candidate" ] && "$candidate" -m PyInstaller --version >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

check_v4_idle() {
  if ! /usr/bin/curl -fsS --max-time 5 "$V4_STATUS_URL" >/tmp/studioos-v4-precheck.json 2>/dev/null; then
    log "V4 service is currently offline; continuing with clean install."
    return 0
  fi
  /usr/bin/python3 - /tmp/studioos-v4-precheck.json <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
recording = bool(data.get("recording"))
post_state = (data.get("postRecord") or {}).get("state", "idle")
active_states = {
    "queued", "waiting_for_files", "backing_up", "copying_masters",
    "creating_proxies", "copying_proxies", "copying_audio", "cancelling",
}
if recording or post_state in active_states:
    sys.stderr.write(f"ABORT: V4 is busy (recording={recording}, postRecord.state={post_state})\n")
    sys.exit(1)
print(f"V4 pre-check OK: recording={recording}, postRecord.state={post_state}")
PY
  rm -f /tmp/studioos-v4-precheck.json
}

log "Checking live V4 service is idle..."
check_v4_idle

PYTHON_BIN="$(find_pyinstaller_python)" || {
  echo "ERROR: Could not find a Python with PyInstaller installed. Set STUDIOOS_PYINSTALLER_PYTHON." >&2
  exit 1
}
log "Using PyInstaller Python: $PYTHON_BIN"

log "Creating isolated git worktree at $WORKTREE_DIR for ref $GIT_REF..."
git -C "$REPO_DIR" worktree add --detach "$WORKTREE_DIR" "$GIT_REF"
DEPLOY_COMMIT="$(git -C "$WORKTREE_DIR" rev-parse HEAD)"
log "Building commit $DEPLOY_COMMIT"

log "Running V4 unit test suite in worktree..."
(
  cd "$WORKTREE_DIR/fx30_just_control_v4_local"
  "$PYTHON_BIN" -m unittest discover -s tests -p "test_*.py"
)

log "Building $APP_NAME with PyInstaller..."
BUILD_DIST="$WORKTREE_DIR/dist"
BUILD_WORK="$WORKTREE_DIR/build"
(
  cd "$WORKTREE_DIR/fx30_just_control_v4_local"
  "$PYTHON_BIN" -m PyInstaller --noconfirm --clean \
    --distpath "$BUILD_DIST" \
    --workpath "$BUILD_WORK" \
    "StudioOS V4 Service.spec"
)

NEW_APP="$BUILD_DIST/$APP_NAME"
if [ ! -d "$NEW_APP" ]; then
  echo "ERROR: Expected built bundle at $NEW_APP" >&2
  exit 1
fi

log "Re-checking live V4 service is still idle before swap..."
check_v4_idle

mkdir -p "$BACKUP_ROOT" "$INSTALL_DIR"
DISPLACED_DIR="$INSTALL_DIR/.v4-displaced.$STAMP"
if [ -d "$INSTALLED_APP" ]; then
  log "Preserving rollback copy at $DISPLACED_DIR/$APP_NAME"
  mkdir -p "$DISPLACED_DIR"
  mv "$INSTALLED_APP" "$DISPLACED_DIR/$APP_NAME"
fi

log "Installing new bundle to $INSTALLED_APP"
/usr/bin/ditto "$NEW_APP" "$INSTALLED_APP"

SIGNING_IDENTITY="${STUDIOOS_SIGNING_IDENTITY:-}"
if [ -z "$SIGNING_IDENTITY" ]; then
  SIGNING_IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(Developer ID Application:.*\)"/\1/p' | head -n 1 || true)"
fi
if [ -z "$SIGNING_IDENTITY" ]; then
  SIGNING_IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(StudioOS Code Signing\)"/\1/p' | head -n 1 || true)"
fi
if [ -n "$SIGNING_IDENTITY" ]; then
  log "Signing $INSTALLED_APP with persistent identity: $SIGNING_IDENTITY"
  /usr/bin/codesign --force --deep --sign "$SIGNING_IDENTITY" "$INSTALLED_APP"
  /usr/bin/codesign --verify --deep --strict "$INSTALLED_APP"
else
  log "No persistent signing identity found; keeping ad-hoc signature (run scripts/setup_signing_cert.sh once to preserve TCC permissions across rebuilds)."
fi

if [ -f "$PLIST_PATH" ]; then
  UID_NUM="$(id -u)"
  log "Reloading LaunchAgent via bootout + bootstrap..."
  launchctl bootout "gui/$UID_NUM" "$PLIST_PATH" >/dev/null 2>&1 || true
  sleep 1
  launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
else
  log "WARNING: LaunchAgent plist not found at $PLIST_PATH; skipped reload."
fi

log "Waiting for V4 service to come online..."
for _ in $(seq 1 20); do
  if /usr/bin/curl -fsS --max-time 3 "$V4_STATUS_URL" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

/usr/bin/curl -fsS --max-time 5 "$V4_STATUS_URL" | /usr/bin/python3 -c '
import json, sys
d = json.load(sys.stdin)
print("V4 status OK:", {
    "recording": d.get("recording"),
    "postRecordState": (d.get("postRecord") or {}).get("state"),
    "readinessOk": (d.get("postRecordReadiness") or {}).get("ok"),
    "audioDeviceFound": (d.get("audio_backup") or {}).get("device_found"),
})
'

/usr/bin/curl -fsS --max-time 5 "$V4_LEVELS_URL" | /usr/bin/python3 -c '
import json, sys
d = json.load(sys.stdin)
print("Live VU check:", {
    "monitoring": d.get("monitoring"),
    "stale": d.get("stale"),
    "dropped_frames": d.get("dropped_frames"),
    "meters": len(d.get("meters") or []),
})
'

log "Deployment complete! Commit: $DEPLOY_COMMIT"
log "Rollback bundle (if needed): $DISPLACED_DIR/$APP_NAME"
