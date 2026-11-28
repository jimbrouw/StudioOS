#!/usr/bin/env python3
"""Show whether the whole STOP -> LucidLink delivery sequence has finished.

Companion polls this for the page 4 LUCID DONE button. Green means the last
take is fully delivered and verified, so RECORD can be pressed again.
"""

import argparse
import json
import time
from pathlib import Path
from urllib.request import urlopen


STATUS_URL = "http://127.0.0.1:3060/v4/status"
STATE_FILE = Path.home() / "Library/Application Support/StudioOS/Run/lucid-delivery-watch.json"
NO_JOB_TIMEOUT_SECONDS = 180
STALE_ATTENTION_SECONDS = 20
ACTIVE_POST_STATES = {
    "queued",
    "waiting_for_files",
    "backing_up",
    "copying_masters",
    "copying_obs_audio_stems",
    "waiting_for_proxies",
    "copying_proxies",
    "cancelling",
}
STEP_LABELS = {
    "queued": "STARTING",
    "waiting_for_files": "FINALISING",
    "backing_up": "BACKUP",
    "copying_masters": "MASTERS",
    "copying_obs_audio_stems": "AUDIO",
    "waiting_for_proxies": "PROXIES",
    "copying_proxies": "PROXIES",
    "cancelling": "CANCELLING",
}


def fetch_status(url=STATUS_URL, timeout=2):
    try:
        with urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def read_state(state_file=STATE_FILE):
    try:
        return json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def write_state(state, state_file=STATE_FILE):
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_file.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(state_file)


def clock(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def evaluate(status, state, now):
    """Return (phase, detail lines, new state) for one poll."""
    state = dict(state)
    if status is None:
        if state.get("pending"):
            return "wait", ["NO REPLY", clock(now - state["stoppedAt"])], state
        return "offline", ["V4 OFFLINE"], state

    summary = status.get("postRecordSummary") or {}
    job_id = summary.get("jobId")
    post_state = (status.get("postRecord") or {}).get("state")
    running = summary.get("state") == "running" or post_state in ACTIVE_POST_STATES

    if status.get("recording"):
        state = {"recordingBaseline": job_id, "lastDoneSeconds": state.get("lastDoneSeconds")}
        return "recording", ["RECORDING", "PRESS STOP"], state

    deferred = status.get("deferredRecordings") or []
    incomplete = [job for job in deferred if job.get("state") in {"pending", "failed", "attention", "stopping"}]
    if incomplete and not running:
        state = {"deferred": True, "lastDoneSeconds": state.get("lastDoneSeconds")}
        if any(job.get("state") in {"failed", "attention", "stopping"} for job in incomplete):
            return "failed", ["CHECK", "PENDING"], state
        return "wait", ["PENDING", f"{len(incomplete)} TAKES"], state
    if state.get("deferred") and running:
        state = {
            "pending": True,
            "baselineJobId": None,
            "stoppedAt": now,
            "lastDoneSeconds": state.get("lastDoneSeconds"),
        }

    if "recordingBaseline" in state:
        state = {
            "pending": True,
            "baselineJobId": state["recordingBaseline"],
            "stoppedAt": now,
            "lastDoneSeconds": state.get("lastDoneSeconds"),
        }
    elif running and not state.get("pending"):
        state.update({"pending": True, "baselineJobId": None, "stoppedAt": now})

    if state.get("pending"):
        elapsed = now - state["stoppedAt"]
        new_job = job_id != state.get("baselineJobId")
        if running:
            return "wait", [STEP_LABELS.get(post_state, "COPYING"), clock(elapsed)], state
        if summary.get("state") == "complete" and new_job:
            state = {"lastDoneSeconds": int(elapsed)}
            return "done", ["RECORD OK", f"TOOK {clock(elapsed)}"], state
        if summary.get("state") == "attention" and (new_job or elapsed > STALE_ATTENTION_SECONDS):
            return "failed", ["CHECK", "DELIVERY"], state
        if elapsed > NO_JOB_TIMEOUT_SECONDS:
            return "failed", ["NO DELIVERY", "JOB SEEN"], state
        return "wait", ["STOPPING", clock(elapsed)], state

    if summary.get("state") == "attention":
        return "failed", ["CHECK", "DELIVERY"], state
    last = state.get("lastDoneSeconds")
    detail = ["READY", f"LAST {clock(last)}"] if isinstance(last, int) else ["READY", "RECORD OK"]
    return "ready", detail, state


def main():
    parser = argparse.ArgumentParser(description="Read the STOP-to-LucidLink delivery status")
    parser.add_argument("--field", choices=("display", "phase"), required=True)
    parser.add_argument("--state-file", default=str(STATE_FILE))
    args = parser.parse_args()

    old_state = read_state(args.state_file)
    phase, detail, state = evaluate(fetch_status(), old_state, time.time())
    if state != old_state:
        write_state(state, args.state_file)
    if args.field == "phase":
        print(f"LUCID {phase.upper()}")
    else:
        print("\n".join(["LUCID", *detail]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
