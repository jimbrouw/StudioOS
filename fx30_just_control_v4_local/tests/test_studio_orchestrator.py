import threading
import unittest
from control_fakes import Cameras, IDLE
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
        self.confirm_calls = []
        self.rodecaster_usb_detected = True
        self.post_record = {"state": "idle"}
        self.fail_start = False

    def prepare(self):
        self.prepare_calls += 1
        return {
            "preparedChannels": ["Channel1", "Channel2", "Channel3"],
            "rodecaster_usb_detected": self.rodecaster_usb_detected,
        }

    def confirm_rodecaster_capacity(self, remaining_minutes, source):
        self.confirm_calls.append((remaining_minutes, source))
        return {"ok": True, "remainingMinutes": remaining_minutes, "source": source}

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
                "justInGuardEnabled": False,
                "studioIdleAutoShutdownMinutes": 0,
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
                patch("studio_orchestrator._http_json", side_effect=Cameras()) as mock_fx30, \
                patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": True, "cc": 17}) as mock_midi:
            rec = orch.record(skip_cameras=False)
            self.assertTrue(rec["ok"])
            self.assertEqual(bridge.start_calls, 1)
            self.assertEqual(mock_midi.call_count, 1)
            self.assertEqual(mock_fx30.call_count, 2)  # POST and terminal poll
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
        with patch("studio_orchestrator._http_json", side_effect=Cameras()), \
                patch.object(orch, "_inspect_just_in_process", return_value={"running": False}), \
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

    def test_one_button_arm_powers_cameras_and_lights_warms_before_justin_and_requires_card_evidence(self):
        bridge = FakeBridge()
        orch = self._make_orchestrator(
            bridge,
            extra={
                "autoConfirmRodecasterOnArm": True,
                "autoConfirmRodecasterMinutes": 600,
                "kasa": {
                    "command": "/usr/local/bin/fake_kasa",
                    "armGroups": ["cameras", "lights"],
                    "offGroups": ["cameras", "lights"],
                    "optionalGroups": ["lights"],
                },
            },
        )
        call_order = []

        def fake_run(cmd, **kwargs):
            call_order.append(("kasa", cmd[1], cmd[2]))
            res = MagicMock()
            # Simulate optional lights failure — must NOT block ARM.
            res.returncode = 0 if cmd[2] == "cameras" else 1
            res.stdout = f"{cmd[2]} ok"
            res.stderr = ""
            return res

        def fake_fx30(**kwargs):
            call_order.append(("fx30",))
            return {"ok": True}

        def fake_justin(**kwargs):
            call_order.append(("justin",))
            return True

        with patch("studio_orchestrator.subprocess.run", side_effect=fake_run), \
                patch.object(orch, "_check_fx30_warm", side_effect=fake_fx30), \
                patch.object(orch, "_ensure_just_in_ready", side_effect=fake_justin):
            res = orch.arm(skip_cameras=False, synchronous=True)

        self.assertTrue(res["ok"])
        self.assertEqual(set(call_order[:2]), {("kasa", "on", "cameras"), ("kasa", "on", "lights")})
        # FX30 warm MUST finish before Just In Mac opens!
        self.assertLess(call_order.index(("fx30",)), call_order.index(("justin",)))
        self.assertFalse(res["rodecasterAutoConfirm"]["ok"])
        self.assertEqual(bridge.confirm_calls, [])
        self.assertIn("warnings", res["kasa"])

    def test_shut_down_studio_turns_off_cameras_and_lights_while_lucidlink_continues(self):
        bridge = FakeBridge()
        bridge.recording = False
        bridge.post_record = {"state": "copying_masters"}
        orch = self._make_orchestrator(
            bridge,
            extra={
                "kasa": {
                    "command": "/usr/local/bin/fake_kasa",
                    "armGroups": ["cameras", "lights"],
                    "offGroups": ["cameras", "lights"],
                    "optionalGroups": ["lights"],
                },
            },
        )
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append((cmd[1], cmd[2]))
            res = MagicMock()
            res.returncode = 0
            res.stdout = "one: OFF\ntwo: OFF\nthree: OFF"
            res.stderr = ""
            return res

        with patch("studio_orchestrator._http_json", side_effect=Cameras()), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True, "alreadyClosed": False, "forced": False}) as mock_quit, \
                patch("studio_orchestrator.subprocess.run", side_effect=fake_run):
            res = orch.cams_off()

        self.assertTrue(res["ok"])
        self.assertTrue(res["lucidLinkContinuing"])
        mock_quit.assert_called_once()
        self.assertEqual(set(commands), {("off", "cameras"), ("off", "lights"), ("status", "cameras"), ("status", "lights")})
        self.assertIn("LucidLink transfer continuing", orch.status()["detail"])

    def test_just_in_guard_quits_on_high_idle_memory_or_idle_timeout_never_during_recording(self):
        bridge = FakeBridge()
        orch = self._make_orchestrator(
            bridge,
            extra={"justInMaxIdleMemoryMB": 6144, "justInMaxIdleMinutes": 20},
        )

        # Never touch Just In Mac while recording, even if RAM is high.
        bridge.recording = True
        with patch.object(orch, "_inspect_just_in_process", return_value={"running": True, "pids": [42], "rssMB": 9000.0}), \
                patch.object(orch, "_quit_just_in") as mock_quit:
            res = orch.just_in_guard_tick(now=100.0)
        self.assertEqual(res["action"], "none")
        mock_quit.assert_not_called()

        # When idle and RAM >= 6144 MB, auto-quit immediately.
        bridge.recording = False
        with patch.object(orch, "_inspect_just_in_process", return_value={"running": True, "pids": [42], "rssMB": 6500.0}), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True, "forced": False}) as mock_quit:
            res = orch.just_in_guard_tick(now=200.0)
        self.assertEqual(res["action"], "quit")
        self.assertIn("6500 MB", res["reason"])
        mock_quit.assert_called_once()

        # When idle and RAM is low, stay open until > 20 minutes idle, then auto-quit.
        with patch.object(orch, "_inspect_just_in_process", return_value={"running": True, "pids": [43], "rssMB": 1200.0}), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True, "forced": False}) as mock_quit:
            res1 = orch.just_in_guard_tick(now=1000.0)
            self.assertEqual(res1["action"], "none")
            res2 = orch.just_in_guard_tick(now=1000.0 + 19 * 60)
            self.assertEqual(res2["action"], "none")
            res3 = orch.just_in_guard_tick(now=1000.0 + 21 * 60)
            self.assertEqual(res3["action"], "quit")
            self.assertIn("idle", res3["reason"])
            mock_quit.assert_called_once()

    def test_studio_idle_auto_shutdown_after_60_minutes_preserves_lucidlink_and_never_runs_while_recording(self):
        bridge = FakeBridge()
        bridge.post_record = {"state": "copying_masters"}
        orch = self._make_orchestrator(
            bridge,
            extra={
                "studioIdleAutoShutdownMinutes": 60,
                "studioIdleCheckIntervalSeconds": 300,
                "kasa": {
                    "command": "/usr/local/bin/fake_kasa",
                    "armGroups": ["cameras", "lights"],
                    "offGroups": ["cameras", "lights"],
                    "optionalGroups": ["lights"],
                },
            },
        )

        # Never shuts down while recording.
        bridge.recording = True
        with patch.object(orch, "_check_kasa_any_on") as mock_check:
            res = orch.studio_idle_shutdown_tick(now=100.0, force_check=True)
        self.assertEqual(res["action"], "none")
        mock_check.assert_not_called()

        # Idle with cameras & light ON: tracks at t=1000, stays ON at 55m, shuts down at 61m.
        bridge.recording = False
        on_probe = {"checked": True, "anyOn": True, "onPlugs": ["camera-one", "light-one"]}
        with patch.object(orch, "_check_kasa_any_on", return_value=on_probe), \
                patch.object(orch, "cams_off", return_value={"ok": True, "lucidLinkContinuing": True}) as mock_off:
            t0 = orch.studio_idle_shutdown_tick(now=1000.0, force_check=True)
            self.assertEqual(t0["action"], "tracking")
            mock_off.assert_not_called()

            t55 = orch.studio_idle_shutdown_tick(now=1000.0 + 55 * 60, force_check=True)
            self.assertEqual(t55["action"], "tracking")
            mock_off.assert_not_called()

            t61 = orch.studio_idle_shutdown_tick(now=1000.0 + 61 * 60, force_check=True)
            self.assertEqual(t61["action"], "shutdown")
            self.assertTrue(t61["shutdown"]["lucidLinkContinuing"])
            mock_off.assert_called_once()
            self.assertIsNotNone(orch.status()["idleAutoShutdown"]["lastAutoShutdownAt"])


if __name__ == "__main__":
    unittest.main()
