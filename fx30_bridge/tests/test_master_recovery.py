import unittest
from unittest.mock import patch
from pathlib import Path

import bridge


class MasterRecoveryTests(unittest.TestCase):
    def setUp(self):
        with bridge.STATE_LOCK:
            bridge.STATE["ingest_running"] = True
            bridge.STATE["last_master_camera_id"] = None

    @patch("bridge.notify_mac")
    @patch("bridge.log_event")
    @patch("bridge.restart_warm_controllers_after_ingest", return_value=[])
    @patch("bridge.stop_warm_controllers_for_ingest")
    @patch("bridge.verify_local_media", return_value={"ok": True, "width": 3840, "height": 2160})
    @patch("bridge.extract_downloaded_file", return_value="/tmp/CAMERA_B.MP4")
    @patch("bridge.run_camera_command_streaming", return_value={"id": "fx30-b", "ok": True})
    def test_targeted_recovery_runs_only_selected_camera(
        self,
        run_camera,
        _extract,
        _verify,
        _stop_warm,
        _restart_warm,
        _log,
        _notify,
    ):
        config = {
            "ingestTimeoutSeconds": 1800,
            "cameras": [
                {"id": "fx30-a", "enabled": True},
                {"id": "fx30-b", "enabled": True},
                {"id": "fx30-c", "enabled": True},
            ],
        }

        bridge.run_master_recovery_job(config, "fx30-b")

        run_camera.assert_called_once_with(config["cameras"][1], "masterIngest", 1800)
        with bridge.STATE_LOCK:
            self.assertEqual(bridge.STATE["last_master_camera_id"], "fx30-b")
            self.assertTrue(bridge.STATE["last_master_ok"])

    @unittest.skipUnless(Path(bridge.__file__).with_name("config.json").exists(),
                         "Deployment configuration is machine-local and not committed")
    def test_all_emergency_master_commands_use_exact_wired_mac(self):
        config = bridge.load_config(Path(bridge.__file__).with_name("config.json"))
        expected = {
            "fx30-a": ("9C:69:D3:3A:8C:9F", "CAMERA 1"),
            "fx30-b": ("9C:69:D3:21:76:61", "CAMERA 2"),
            "fx30-c": ("9C:69:D3:3A:8C:6F", "CAMERA 3"),
        }

        for camera in bridge.enabled_cameras(config):
            mac, destination = expected[camera["id"]]
            command = camera["masterIngestCommand"]
            self.assertEqual(camera["mac"], mac)
            self.assertEqual(command[command.index("--mac") + 1], mac)
            self.assertEqual(command[command.index("--camera") + 1], camera["id"])
            self.assertEqual(command[command.index("--action") + 1], "ingest-master")
            self.assertIn(destination, command[command.index("--dest") + 1])


if __name__ == "__main__":
    unittest.main()
