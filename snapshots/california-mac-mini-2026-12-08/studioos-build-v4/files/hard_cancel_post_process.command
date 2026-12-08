#!/bin/bash
set -u

STATUS_URL="http://127.0.0.1:3060/v4/status"
CANCEL_URL="http://127.0.0.1:3060/v4/post-record/cancel"
TIMEOUT_SECONDS=20

status="$(/usr/bin/curl -fsS --max-time 5 "$STATUS_URL" 2>/dev/null)" || {
  /bin/echo "HARD CANCEL FAILED: V4 status unavailable"
  exit 1
}

job_id="$(/bin/echo "$status" | /usr/bin/python3 -c '
import json, sys
data = json.load(sys.stdin)
post = data.get("postRecord") or {}
if data.get("recording"):
    raise SystemExit(2)
if not post.get("cancellable") or not post.get("jobId"):
    raise SystemExit(3)
print(post["jobId"])
' 2>/dev/null)"
case "$?" in
  0) ;;
  2) /bin/echo "HARD CANCEL REFUSED: recording is active"; exit 1 ;;
  3) /bin/echo "HARD CANCEL: no active post-record job"; exit 0 ;;
  *) /bin/echo "HARD CANCEL FAILED: invalid V4 status"; exit 1 ;;
esac

if ! /usr/bin/curl -fsS --max-time 5 -X POST "$CANCEL_URL" >/dev/null; then
  /bin/echo "HARD CANCEL FAILED: V4 rejected the request"
  exit 1
fi

deadline=$((SECONDS + TIMEOUT_SECONDS))
while [ "$SECONDS" -lt "$deadline" ]; do
  status="$(/usr/bin/curl -fsS --max-time 3 "$STATUS_URL" 2>/dev/null || true)"
  outcome="$(/bin/echo "$status" | /usr/bin/python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print("waiting")
    raise SystemExit
post = data.get("postRecord") or {}
summary = data.get("postRecordSummary") or {}
if post.get("jobId") == sys.argv[1] and post.get("state") == "cancelled":
    print("cancelled")
elif summary.get("jobId") == sys.argv[1] and summary.get("state") == "complete":
    print("completed")
else:
    print("waiting")
' "$job_id" 2>/dev/null)"
  case "$outcome" in
    cancelled) /bin/echo "POST PROCESS HARD CANCEL CONFIRMED: $job_id"; exit 0 ;;
    completed) /bin/echo "POST PROCESS ALREADY COMPLETED: $job_id"; exit 0 ;;
  esac
  /bin/sleep 1
done

/bin/echo "HARD CANCEL REQUESTED BUT NOT CONFIRMED: $job_id"
exit 1
