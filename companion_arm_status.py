#!/usr/bin/env python3

import argparse
import json
import time
from pathlib import Path


def status():
    path = Path.home() / "Library/Application Support/StudioOS/State/companion-arm.json"
    try:
        event = json.loads(path.read_text())
        phase = event["phase"]
        elapsed = int(time.time() - event["time"])
        if phase == "checking" and 0 <= elapsed <= 225:
            return phase, f"{elapsed // 60:02d}:{elapsed % 60:02d}"
        if phase == "ready" and 0 <= elapsed <= 900:
            from scripts.studio_command import request
            state = request("/studio/state")
            if (state.get("enabled") and state.get("state") == "armed" and not state.get("maintenance")
                    and not state.get("reconciliationRequired") and not state.get("criticalError")):
                return phase, "ARMED"
        return "blocked", event.get("error", "CHECK V4")
    except FileNotFoundError:
        return "standby", "PRESS ARM"
    except Exception:
        return "blocked", "CHECK V4"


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
