import threading
import unittest
from unittest.mock import MagicMock, patch

from studio_orchestrator import StudioOrchestrator


class FakeBridge:
    def __init__(self):
        self.recording = False
        self.obs_host = "127.0.0.1"
        self.obs_port = 4455
        self.obs_timeout = 2.0
        self.obs_password = None
        self.api = MagicMock()
        self.api.all_channels.return_value = ["Channel1", "Channel2", "Channel3"]
        self.prepare_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.fail_start = False

    def prepare(self):
        self.prepare_calls += 1
        return {"preparedChannels": ["Channel1", "Channel2", "Channel3"], "rodecaster_usb_detected": True}

    def start_recording(self, proposed_filename=""):
        self.start_calls += 1
        if self.fail_start:
            raise RuntimeError("Just In capacity blocked")
        self.recording = True
        return {"ok": True, "action": "start", "channels": ["Channel1", "Channel2", "Channel3"]}

    def stop_recording(self):
        self.stop_calls += 1
        self.recording = False
        return {"ok": True, "action": "stop", "channels": ["Channel1", "Channel2", "Channel3"]}


class StudioOrchestratorTests(unittest.TestCase):
    def _make_orchestrator(self, bridge, extra=None):
        cfg = {
            "orchestrator": {
                "enabled": True,
                "quitJustInAfterStopSeconds": 0,
                "kasa": {"cameraPlugs": ["192.168.50.102", "192.168.50.103"]},
                "rodecasterMidi": {"enabled": True, "cc": 17},
                "obs": {"enabled": False},
                "zowie": {"enabled": False},
                **(extra or {}),
            }
        }
        return StudioOrchestrator(bridge, cfg)

    def test_record_and_double_stop_only_toggles_rodecaster_midi_once(self):
        bridge = FakeBridge()
        orch = self._make_orchestrator(bridge)

        with patch.object(orch, "_check_fx30_warm", return_value={"ok": True}), \
                patch("studio_orchestrator._http_json", return_value={"ok": True}) as mock_fx30, \
                patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": True, "cc": 17}) as mock_midi:
            rec = orch.record(skip_cameras=False)
            self.assertTrue(rec["ok"])
            self.assertEqual(bridge.start_calls, 1)
            self.assertEqual(mock_midi.call_count, 1)
            self.assertEqual(mock_fx30.call_count, 1)
            self.assertTrue(orch.status()["rodecasterMidiActive"])

            stop1 = orch.stop()
            self.assertTrue(stop1["ok"])
            self.assertEqual(mock_midi.call_count, 2)  # 1 start + 1 stop
            self.assertFalse(orch.status()["rodecasterMidiActive"])

            # A second STOP must NEVER send another RØDECaster MIDI toggle!
            stop2 = orch.stop()
            self.assertTrue(stop2["alreadyStopped"])
            self.assertEqual(mock_midi.call_count, 2)

    def test_skip_cameras_emergency_record_bypasses_fx30_cleanly(self):
        bridge = FakeBridge()
        orch = self._make_orchestrator(bridge)

        with patch.object(orch, "_check_fx30_warm", return_value={"ok": False, "error": "FX30 offline"}), \
                patch("studio_orchestrator._http_json") as mock_fx30, \
                patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": True, "cc": 17}) as mock_midi:
            rec = orch.record(skip_cameras=True)
            self.assertTrue(rec["ok"])
            self.assertTrue(rec["fx30"]["skipped"])
            mock_fx30.assert_not_called()
            self.assertEqual(mock_midi.call_count, 1)

            stop = orch.stop()
            self.assertTrue(stop["ok"])
            self.assertTrue(stop["fx30"]["skipped"])
            mock_fx30.assert_not_called()
            self.assertEqual(mock_midi.call_count, 2)

    def test_failed_v4_start_never_triggers_fx30_or_rodecaster_midi(self):
        bridge = FakeBridge()
        bridge.fail_start = True
        orch = self._make_orchestrator(bridge)

        with patch.object(orch, "_check_fx30_warm", return_value={"ok": True}), \
                patch("studio_orchestrator._http_json") as mock_fx30, \
                patch("studio_orchestrator.send_coremidi_cc") as mock_midi:
            with self.assertRaises(RuntimeError):
                orch.record(skip_cameras=False)
            mock_fx30.assert_not_called()
            mock_midi.assert_not_called()
            self.assertFalse(orch.status()["rodecasterMidiActive"])

    def test_cams_off_blocks_during_recording_and_powers_off_when_idle(self):
        bridge = FakeBridge()
        bridge.recording = True
        orch = self._make_orchestrator(bridge)
        with self.assertRaises(RuntimeError):
            orch.cams_off()

        bridge.recording = False
        with patch("studio_orchestrator._http_json", return_value={"state": {"recording": False, "ingest_running": False}}), \
                patch("studio_orchestrator.set_plugs", return_value={"ok": True, "desiredOn": False, "plugs": []}) as mock_plugs:
            res = orch.cams_off()
        self.assertTrue(res["ok"])
        mock_plugs.assert_called_once()

    def test_arm_synchronous_runs_kasa_justin_fx30_and_prepare(self):
        bridge = FakeBridge()
        orch = self._make_orchestrator(bridge)
        with patch.object(orch, "_power_kasa", return_value={"ok": True}) as mock_kasa, \
                patch.object(orch, "_ensure_just_in_ready", return_value=True), \
                patch.object(orch, "_check_fx30_warm", return_value={"ok": True}):
            res = orch.arm(skip_cameras=False, synchronous=True)
        self.assertTrue(res["ok"])
        mock_kasa.assert_called_once_with(True)
        self.assertEqual(bridge.prepare_calls, 1)
        self.assertEqual(orch.status()["state"], "armed")


if __name__ == "__main__":
    unittest.main()
