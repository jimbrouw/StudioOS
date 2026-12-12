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
