#!/usr/bin/env python3

import argparse
import os
import time
from pathlib import Path


RUN_DIR = Path.home() / "Library/Application Support/StudioOS/Run"
LOCK_DIR = RUN_DIR / "companion-arm-fx30.lock"
STARTING_FILE = RUN_DIR / "companion-arm-fx30.starting"
STATUS_FILE = RUN_DIR / "companion-arm-fx30.status"


def process_running() -> bool:
    try:
        process_id = int((LOCK_DIR / "pid").read_text(encoding="utf-8").strip())
        os.kill(process_id, 0)
        return True
    except (FileNotFoundError, ProcessLookupError, ValueError, PermissionError):
        return False


def read_status() -> tuple[str, str]:
    try:
        lines = STATUS_FILE.read_text(encoding="utf-8").splitlines()
        return lines[0], lines[1]
    except (FileNotFoundError, IndexError):
        return "standby", "PRESS ARM"


def status() -> tuple[str, str]:
    if process_running():
        try:
            started_at = int((LOCK_DIR / "started-at").read_text(encoding="utf-8").strip())
        except (FileNotFoundError, ValueError):
            started_at = int(time.time())
        elapsed = max(0, int(time.time()) - started_at)
        return "checking", f"{elapsed // 60:02d}:{elapsed % 60:02d}"
    if STARTING_FILE.exists():
        return "checking", "00:00"
    return read_status()


def main() -> int:
    parser = argparse.ArgumentParser(description="Read the Companion ARM worker status")
    parser.add_argument("--field", choices=("display", "phase"), required=True)
    args = parser.parse_args()
    phase, detail = status()
    if args.field == "phase":
        print(f"ARM {phase.upper()}")
    else:
        print(f"ARM\n{phase.upper()}\n{detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
