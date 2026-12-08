#!/usr/bin/env python3
"""Persist and display the camera power warm-up countdown for Companion."""

import argparse
import json
import time
from pathlib import Path


DEFAULT_STATUS_FILE = (
    Path.home() / "Library/Application Support/StudioOS/Run/camera-power-countdown.json"
)
WARM_UP_SECONDS = 20


def write_state(state, status_file=DEFAULT_STATUS_FILE, started_at=None):
    status_file = Path(status_file)
    status_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"state": state, "startedAt": int(time.time() if started_at is None else started_at)}
    temporary = status_file.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(status_file)


def read_state(status_file=DEFAULT_STATUS_FILE):
    try:
        return json.loads(Path(status_file).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"state": "standby"}


def current_status(status_file=DEFAULT_STATUS_FILE, now=None):
    state = read_state(status_file)
    phase = state.get("state", "standby")
    if phase == "warming":
        elapsed = max(0, int((time.time() if now is None else now) - state.get("startedAt", 0)))
        remaining = max(0, WARM_UP_SECONDS - elapsed)
        if remaining:
            return "warming", f"{remaining:02d} SEC"
        return "active", "ACTIVE"
    if phase == "failed":
        return "failed", "POWER FAILED"
    return "standby", "PRESS ON"


def main():
    parser = argparse.ArgumentParser(description="Read or update the camera warm-up countdown")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--start", action="store_true")
    action.add_argument("--failed", action="store_true")
    action.add_argument("--standby", action="store_true")
    action.add_argument("--field", choices=("display", "phase"))
    parser.add_argument("--status-file", default=str(DEFAULT_STATUS_FILE))
    args = parser.parse_args()

    if args.start:
        write_state("warming", args.status_file)
        return 0
    if args.failed:
        write_state("failed", args.status_file)
        return 0
    if args.standby:
        write_state("standby", args.status_file)
        return 0

    phase, detail = current_status(args.status_file)
    if args.field == "phase":
        print(f"CAMERAS {phase.upper()}")
    else:
        print(f"CAMERAS\n{phase.upper()}\n{detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
