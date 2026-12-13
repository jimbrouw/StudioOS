import unittest
from unittest.mock import patch
import bridge


class PowerSafety(unittest.TestCase):
    def test_partial_stop(self):
        with patch.dict(bridge.STATE, recording=True), patch.object(bridge, "log_event"), \
             patch.object(bridge, "notify_studio_event"), patch.object(
                 bridge, "run_camera_command", side_effect=[{"ok": True}, {"ok": False}]):
            bridge.run_record_action_job({"cameras": [{"id": "a"}, {"id": "b"}]}, "stop")
            self.assertTrue(bridge.STATE["recording"])
            self.assertEqual(bridge.STATE["cameras"]["b"], "unknown")

    def test_reservation_fences_browser_ingest_and_restart(self):
        cfg = {"cameras": [{"id": x} for x in "abc"]}
        def status(c, *_):
            return dict(id=c["id"], ok=True, recordingState="not_recording")
        with patch.dict(bridge.STATE, recording=False, record_action_running=False, ingest_running=False,
                        browser_running=False, auto_ingest_scheduled_at=None), patch.object(
                            bridge, "run_camera_command", side_effect=status):
            for busy in ("browser_running", "ingest_running", "auto_ingest_scheduled_at"):
                with patch.dict(bridge.STATE, **{busy: True}), self.assertRaises(RuntimeError):
                    bridge.reserve_power(cfg, "reserve", None)
            token = bridge.reserve_power(cfg, "reserve", None)["token"]
            with self.assertRaises(RuntimeError):
                bridge.run_record_action_job(cfg, "start")
            with patch.object(bridge, "BOOT", "another"):
                self.assertFalse(bridge.reserve_power(cfg, "validate", token)["ok"])
            self.assertTrue(bridge.reserve_power(cfg, "release", token)["ok"])

    def test_duplicate_and_late_action(self):
        import io
        import json
        handler = bridge.BridgeHandler.__new__(bridge.BridgeHandler)
        handler.config = {"cameras": [{"id": key} for key in "abc"]}
        def call(action, take, command):
            body = json.dumps(dict(commandId=command, takeId=take)).encode()
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.handle_record_action(action)
            return response.call_args.args[1:]
        with patch.dict(bridge.STATE, recording=False, record_action_running=False,
                        ingest_running=False, browser_running=False, powerReserved=False, commands={}), \
                patch.object(bridge, "Thread") as worker, patch.object(bridge, "json_response") as response, \
                patch.object(bridge, "log_event"):
            self.assertEqual(call("start", "A", "one")[0], 200)
            bridge.STATE.update(recording=True, record_action_running=False, commandOk=True)
            self.assertEqual(call("stop", "A", "two")[0], 200)
            bridge.STATE.update(recording=False, record_action_running=False, commandOk=True)
            self.assertEqual(call("start", "A", "one")[0], 200)
            self.assertEqual(worker.call_count, 2)
            self.assertEqual(call("start", "B", "three")[0], 200)
            bridge.STATE.update(recording=True, record_action_running=False)
            self.assertEqual(call("stop", "A", "four")[0], 409)
            self.assertEqual(call("stop", None, "five")[0], 409)
            self.assertEqual(worker.call_count, 3)

    def test_interrupted_camera_journal(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp, patch.object(bridge, "ACTION_FILE", Path(tmp)/"actions.json"), \
                patch.dict(bridge.STATE, commands={"one": {"terminal": False, "ok": True}},
                           commandId="one", takeId="A", record_action_running=True,
                           recording=False, cameras={"a": "starting"}):
            bridge.save_actions()
            bridge.STATE.update(takeId=None, cameras={}, commands={})
            bridge.restore_actions()
            self.assertEqual(bridge.STATE["takeId"], "A")
            self.assertTrue(bridge.STATE["recording"])
            self.assertEqual(bridge.STATE["cameras"]["a"], "unknown")
            self.assertFalse(bridge.STATE["commands"]["one"]["ok"])

    def test_terminal_state_from_one_shot_helper(self):
        camera = dict(id="a", warmConnection=False, statusCommand=["/simulated"])
        with patch.object(bridge.subprocess, "run") as helper:
            helper.return_value.returncode = 0
            helper.return_value.stdout = 'SONY_REC_RESULT {"ok":true,"recordingState":"not_recording"}'
            helper.return_value.stderr = ""
            result = bridge.run_camera_command(camera, "status")
            self.assertEqual(result["recordingState"], "not_recording")
            helper.return_value.stdout = "ok"
            self.assertFalse(bridge.run_camera_command(camera, "status")["ok"])
