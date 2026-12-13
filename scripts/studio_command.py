"""One local command client. Never resubmit after an ambiguous HTTP failure."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
import uuid

BASE = os.getenv("STUDIO_V4_URL", "http://127.0.0.1:3060").rstrip("/")
STATE = Path.home() / "Library/Application Support/StudioOS/State"


def request(path, body=None):
    req = Request(BASE + path, data=None if body is None else json.dumps(body).encode(),
                  headers={"Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=220 if body else 3) as reply:
            return json.load(reply)
    except HTTPError as exc:
        raise RuntimeError(json.load(exc).get("error") or str(exc)) from exc


def dispatch(action, args, cid):
    body = {"commandId": cid}
    if action in ("archive", "cancel") and not args:
        route = "/v4/post-record/cancel" if action == "cancel" else "/v4/storage/rodecaster-archive"
        result = request(route, body)
        if result.get("ok") is not True or result.get("commandId") != cid:
            raise RuntimeError(result.get("error") or "Operation not admitted")
        return result
    if action == "stop":
        value = os.getenv("DEFER_UPLOAD", "").lower()
        if value not in ("", "true", "false", "0", "1", "yes", "no"):
            raise ValueError("INVALID DEFER_UPLOAD VALUE")
        if any(a not in ("--no-upload", "--defer-upload") for a in args):
            raise ValueError("UNKNOWN OPTION")
        body["deferUpload"] = bool(args) or value in ("true", "1", "yes")
        body["takeId"] = request("/studio/state")["takeId"]
    elif args == ["--skip-sony"] and action in ("record", "arm"):
        body["skipCameras"] = True
    elif args:
        raise ValueError("UNKNOWN OPTION")
    if action == "arm":
        body["synchronous"] = True
    result = request("/studio/" + action, body)
    if (result.get("ok") is not True or result.get("commandId") != cid
            or result.get("action") != action):
        raise RuntimeError(result.get("error") or "Unconfirmed command outcome")
    if action == "arm" and not result.get("completedAt"):
        raise RuntimeError("ARM still pending")
    if action == "record" and not result.get("takeId"):
        raise RuntimeError("Missing take identity")
    if action == "cams-off":
        power = result["kasa"]
        if power.get("ok") is not True or power.get("desiredOn") is not False:
            raise RuntimeError("OFF not verified")
    return result


def save(action, phase, cid, **details):
    path = STATE / ("companion-" + action + ".json")
    tmp = path.with_suffix("." + cid)
    with tmp.open("w") as f:
        json.dump(dict(commandId=cid, phase=phase, time=time.time(), **details), f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def launch(action, args, cid):
    STATE.mkdir(parents=True, exist_ok=True)
    # The child inherits this open description. A crash releases the lock.
    with (STATE / "companion-start.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(action.upper() + " BUSY")
        save(action, "checking", cid)
        try:
            subprocess.Popen([sys.executable, __file__, "worker", cid, action, *args],
                             pass_fds=(lock.fileno(),), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            save(action, "blocked", cid, error=str(exc))
            raise
    print(action.upper() + " STARTING")


def main(args):
    worker = args[0] == "worker"
    cid = args[1] if worker else uuid.uuid4().hex
    async_start = args[0] == "launch"
    action, *options = args[2:] if worker else args[1:] if async_start else args
    try:
        if async_start:
            launch(action, options, cid)
        else:
            result = dispatch(action, options, cid)
            if worker:
                save(action, "ready" if action == "arm" else "recording", cid, result=result)
            print(json.dumps(result))
        return 0
    except Exception as exc:
        if worker:
            save(action, "blocked", cid, error=str(exc))
        print(action.upper(), "BLOCKED", str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
