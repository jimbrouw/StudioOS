import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from just_control_api import JustControlApiError
from storage_manager import StorageManager
from v4_bridge import Bridge


class FakeApi:
    def __init__(self, channel_rec=None, fail_api=False):
        self.channel_rec = channel_rec or {"Channel1": True, "Channel2": True, "Channel3": True}
        self.fail_api = fail_api

    def recording_status(self, name):
        if self.fail_api:
            raise JustControlApiError("Connection refused")
        return {"rec": self.channel_rec.get(name, False)}


class RecordingWatchdogAndBridgePhase2Tests(unittest.TestCase):
    def _make_bridge(self, api, audio_status=None):
        bridge = Bridge.__new__(Bridge)
        bridge.lock = threading.RLock()
        bridge.recorder_mode = "just-in"
        bridge.channels = [
            {"name": "Channel1", "enabled": True},
            {"name": "Channel2", "enabled": True},
            {"name": "Channel3", "enabled": True},
        ]
        bridge.api = api
        bridge.recording = True
        bridge.session_started_at = 1700000000.0
        bridge.mac_notifications = True
        bridge.recording_watchdog_enabled = True
        bridge.recording_watchdog_api_failures_threshold = 2
        bridge.recording_watchdog_drop_threshold = 2
        bridge._watchdog_consecutive_api_errors = 0
        bridge._watchdog_channel_drop_counts = {}
        bridge._watchdog_alert_sent = False
        bridge._stopping_recording = False
        bridge.recording_health = {"ok": True, "state": "healthy", "alerts": []}
        bridge.audio_backup_start_error = None
        bridge.email_notifier = MagicMock()
        if audio_status is not None:
            recorder = MagicMock()
            recorder.status.return_value = audio_status
            bridge.audio_backup = recorder
        else:
            bridge.audio_backup = None
        return bridge

    def test_healthy_recording_keeps_state_healthy(self):
        bridge = self._make_bridge(
            FakeApi({"Channel1": True, "Channel2": True, "Channel3": True}),
            audio_status={"recording": True, "process_crashed": False, "dropped_frames": 0},
        )
        with patch("v4_bridge.notify_studio") as mock_notify:
            health = bridge._check_recording_health_once()
        self.assertTrue(health["ok"])
        self.assertEqual(health["state"], "healthy")
        self.assertEqual(health["alerts"], [])
        mock_notify.assert_not_called()
        bridge.email_notifier.notify_alert.assert_not_called()

    def test_mid_take_channel_drop_triggers_alert_after_threshold_and_dedupes(self):
        bridge = self._make_bridge(
            FakeApi({"Channel1": True, "Channel2": False, "Channel3": True}),
            audio_status={"recording": True, "process_crashed": False, "dropped_frames": 0},
        )
        with patch("v4_bridge.notify_studio") as mock_notify:
            first = bridge._check_recording_health_once()
            self.assertEqual(first["state"], "healthy")
            mock_notify.assert_not_called()

            second = bridge._check_recording_health_once()
            third = bridge._check_recording_health_once()
        self.assertFalse(second["ok"])
        self.assertEqual(second["state"], "alert")
        self.assertTrue(any("Channel2" in msg for msg in second["alerts"]))
        self.assertEqual(third["state"], "alert")
        self.assertEqual(mock_notify.call_count, 1)
        self.assertEqual(bridge.email_notifier.notify_alert.call_count, 1)

    def test_recording_paths_prevents_false_alarm_when_recording_status_returns_false(self):
        api = FakeApi({"Channel1": False, "Channel2": False, "Channel3": False})
        api.recording_paths = lambda name: {"paths": [f"/tmp/{name}.mov"]}
        bridge = self._make_bridge(api)
        with patch("v4_bridge.notify_studio") as mock_notify:
            first = bridge._check_recording_health_once()
            second = bridge._check_recording_health_once()
        self.assertEqual(first["state"], "healthy")
        self.assertEqual(second["state"], "healthy")
        mock_notify.assert_not_called()

    def test_api_unreachable_requires_consecutive_threshold_before_alert(self):
        bridge = self._make_bridge(FakeApi(fail_api=True))
        with patch("v4_bridge.notify_studio") as mock_notify:
            first = bridge._check_recording_health_once()
            self.assertEqual(first["state"], "healthy")
            mock_notify.assert_not_called()

            second = bridge._check_recording_health_once()
            self.assertEqual(second["state"], "alert")
            self.assertTrue(any("stopped answering" in msg for msg in second["alerts"]))
            self.assertEqual(mock_notify.call_count, 1)

    def test_coreaudio_crash_triggers_mid_take_alert(self):
        bridge = self._make_bridge(
            FakeApi({"Channel1": True, "Channel2": True, "Channel3": True}),
            audio_status={"recording": False, "process_crashed": True, "dropped_frames": 0},
        )
        with patch("v4_bridge.notify_studio") as mock_notify:
            health = bridge._check_recording_health_once()
        self.assertEqual(health["state"], "alert")
        self.assertTrue(any("CoreAudio" in msg and "crashed" in msg for msg in health["alerts"]))
        self.assertEqual(mock_notify.call_count, 1)

    def test_prune_local_media_blocks_during_recording_and_active_post_record(self):
        bridge = self._make_bridge(FakeApi())
        bridge.post_status = {"state": "idle"}
        with self.assertRaises(RuntimeError):
            bridge.prune_local_media(dry_run=True)

        bridge.recording = False
        bridge.post_status = {"state": "creating_proxies"}
        with self.assertRaises(RuntimeError):
            bridge.prune_local_media(dry_run=True)

    def test_storage_manager_uses_internal_studio_ssd_label_for_internal_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = StorageManager({
                "sourceRoot": str(root / "StudioOS Media" / "JUSTIN-MOVIE_RECS"),
                "proxyWorkingRoot": str(root / "proxies"),
                "deliveryRoot": str(root / "delivery"),
                "storagePolicy": {"stateFile": str(root / "state.json"), "modeFile": str(root / "mode")},
            })
            self.assertEqual(manager.ssd_label, "Internal Studio SSD")

    def test_movie_files_excludes_internal_takes_audio_folder(self):
        from ingest import movie_files

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cam = root / "9_080824_Channel1.mov"
            cam.write_bytes(b"video")
            take_dir = root / "TAKES" / "20261209-080824"
            take_dir.mkdir(parents=True)
            (take_dir / "rodecaster_main_mix.wav").write_bytes(b"wav")
            found = movie_files(root, {".mov", ".mp4", ".mxf", ".wav"})
            self.assertEqual(found, [cam])

    def test_sync_check_flags_truncated_camera_shorter_than_audio(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bridge = self._make_bridge(FakeApi())
            bridge.source_root = root
            bridge.sync_check_enabled = True
            bridge.sync_expected_fps = None
            bridge.sync_expected_sample_rate = 48000
            cam1 = root / "Channel1.mov"
            cam2 = root / "Channel2.mov"
            wav = root / "TAKES" / "take1" / "main_mix.wav"
            wav.parent.mkdir(parents=True)
            cam1.write_bytes(b"x")
            cam2.write_bytes(b"x")
            wav.write_bytes(b"y")
            fake_report = {
                "ok": True,
                "warnings": [],
                "offsets": {},
                "files": {
                    str(cam1): {"has_video": True, "duration_sec": 30.0},
                    str(cam2): {"has_video": True, "duration_sec": 5.0},
                    str(wav): {"has_video": False, "duration_sec": 31.0},
                },
            }
            job = {
                "id": "job-trunc",
                "local_take_dir": str(wav.parent),
                "audio_backup": {"ok": True, "file_path": str(wav)},
            }
            with patch("v4_bridge.check_take_sync", return_value=fake_report):
                summary = bridge._check_take_sync(job, [cam1, cam2])
            self.assertFalse(summary["ok"])
            self.assertEqual(len(summary["truncated_cameras"]), 1)
            self.assertIn("Channel2.mov", summary["truncated_cameras"][0])


if __name__ == "__main__":
    unittest.main()
