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
