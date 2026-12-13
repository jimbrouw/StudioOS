from unittest.mock import Mock, patch
import unittest

import test_control_safety


class Maintenance(unittest.TestCase):
    setUp = test_control_safety.ControlSafety.setUp
    open = test_control_safety.ControlSafety.open

    @patch("studio_orchestrator._http_json")
    def test_blocks_on_disk_until_explicit_release(self, fx):
        o = self.o
        o.bridge.audio_backup = Mock()
        o.bridge.audio_backup.status.return_value = {"recording": False}
        o.bridge._failed_stop_recovery_just_in = lambda: ({}, True)
        fx.return_value = dict(ok=True, cameras=dict.fromkeys("abc", "idle"), token="fx")
        token = o.begin_maintenance()["token"]
        reopened = self.open()
        self.assertTrue(reopened.status()["maintenance"])
        for path in ("/studio/record", "/v4/record/start", "/studio/arm", "/studio/cams-off"):
            with self.assertRaises(RuntimeError):
                reopened.command(path, {}, lambda: self.fail("unexpected mutation"))
        with self.assertRaises(RuntimeError):
            reopened.end_maintenance("wrong")
        fx.return_value = {"ok": False}
        with self.assertRaises(RuntimeError):
            reopened.end_maintenance(token)
        fx.return_value = {"ok": True}
        reopened.end_maintenance(token)
        self.assertFalse(self.open().status()["maintenance"])

    def test_busy(self):
        self.o.bridge.writer_protected = True
        with self.assertRaises(RuntimeError):
            self.o.begin_maintenance()
