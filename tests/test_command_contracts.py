import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
ARM = "strict_studio_arm_v4_local"
REC = "strict_studio_record_v4_local"
STOP = "strict_studio_stop_v4_local"
OFF = "safe_cameras_off_v4_local"
ASYNC = "companion_arm_with_fx30"
SONY_BYPASS = "record_no_camera_v4_local"


class Contracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls, self.error, self.delay = [], None, 0
        self.hold = threading.Event()
        self.hold.set()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.reply(dict(enabled=True, state="recording", takeId="take", stale=False))

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.calls.append((self.path, req))
                owner.hold.wait(25)
                time.sleep(owner.delay)
                self.reply(owner.error or dict(ok=True, action=self.path.split("/")[-1],
                    completedAt="now", commandId=req.get("commandId"), takeId="take",
                    kasa={"ok": True, "desiredOn": False}, skipCameras=req.get("skipCameras", False)))

            def reply(self, body):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.hold.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.env = dict(os.environ, HOME=tmp.name, STUDIO_V4_URL="http://127.0.0.1:%d" % server.server_port)
        self.state = Path(tmp.name) / "Library/Application Support/StudioOS/State"

    def call(self, name, *args, success=True, **env):
        script = ROOT / (name + ".command")
        # Refuse to execute historical shims pointed at a fixed service.
        self.assertIn("studio_command.py", script.read_text())
        run = subprocess.run([str(script), *args], capture_output=True, text=True, timeout=8,
                             env={**self.env, **env})
        self.assertEqual(run.returncode == 0, success, (run.stdout, run.stderr))
        return run.stdout

    def result(self, action, timeout=6):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            data = json.loads((self.state / ("companion-" + action + ".json")).read_text())
            if data["phase"] != "checking":
                return data
            time.sleep(.05)
        self.fail("missing terminal feedback")

    def test_direct(self):
        for name in (ARM, REC, OFF, SONY_BYPASS):
            self.assertTrue(json.loads(self.call(name))["ok"])
            self.assertTrue(self.calls[-1][1]["commandId"])
        self.assertTrue(self.calls[0][1]["synchronous"])
        self.assertTrue(self.calls[-1][1]["skipCameras"])
        for reason in ("unknown", "active", "downloading", "capacity"):
            self.error = {"ok": False, "error": reason}
            for name in (OFF, REC, ARM):
                self.call(name, success=False)
        self.error = {"ok": True, "action": "arm", "alreadyArming": True}
        self.call(ARM, success=False)
        self.call(OFF, success=False)

    def test_stop(self):
        for args, env, defer in (([], "yes", True), ([], "0", False),
                                  (["--no-upload"], "", True), (["--defer-upload"], "", True)):
            self.call(STOP, *args, DEFER_UPLOAD=env)
            self.assertEqual(self.calls[-1][1]["deferUpload"], defer)
            self.assertEqual(self.calls[-1][1]["takeId"], "take")
        self.call(STOP, "--bad", success=False)
        self.call(STOP, DEFER_UPLOAD="bad", success=False)
        self.assertEqual(len(self.calls), 4)

    def test_companion_arm(self):
        self.assertIn("STARTING", self.call(ASYNC))
        self.assertEqual(self.result("arm")["phase"], "ready")
        self.error = {"ok": False, "error": "capacity"}
        self.call(ASYNC)
        self.assertEqual(self.result("arm")["phase"], "blocked")

    def test_slow_record(self):
        self.delay = 20.2
        self.assertIn("RECORD STARTING", self.call(REC + "_launch"))
        self.call(REC + "_launch", success=False)
        self.assertEqual(self.result("record", 26)["phase"], "recording")
        self.assertEqual(len(self.calls), 1)

    def test_operator_paths(self):
        page = (ROOT / "fx30_bridge/bridge.py").read_text().split("DASHBOARD_HTML =", 1)[1].split("def log_event", 1)[0]
        for path in ("recordings/", "cleanup-scan", "cleanup-delete", "rodecaster-archive",
                     "recover-master", "format-card", "emailRecipients"):
            self.assertIn(path, page[:], path)
        self.assertNotIn("backupOverrideAcknowledgment", page)
        swift = next(ROOT.glob("macos_app/*/*/StudioControl.swift")).read_text()
        self.assertIn('["completedAt"]', swift)
        self.assertIn("partialRecording", swift)
