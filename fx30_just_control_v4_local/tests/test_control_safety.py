import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from studio_orchestrator import StudioOrchestrator
from storage_manager import StorageManager
from test_property_bugs_b1_b15 import _MockBridgeForProps
from test_v3_bridge import bridge_with, StartApi
from v4_bridge import Bridge
import ingest


class ControlSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = {"storagePolicy": {"stateFile": str(self.root / "state.json")},
                    "orchestrator": {"quitJustInAfterStopSeconds": 0}}
        self.o = self.open()

    def open(self):
        b = _MockBridgeForProps()
        b.storage_manager = StorageManager(self.cfg)
        b._persist_runtime_state = b.storage_manager.update_state_key
        return StudioOrchestrator(b, self.cfg)

    def test_spawn_denied_start(self):
        helper = self.root / "toggle"
        calls = self.root / "calls"
        helper.write_text(f'#!/bin/bash\necho send >> "{calls}"\necho \'{{"ok":true}}\'\n')
        with patch("studio_orchestrator.resolve_coremidi_helper", return_value=str(helper)):
            receipt = self.o.record(skip_cameras=True)
            helper.chmod(0o700)
            self.o.stop()
        self.assertFalse(calls.exists())
        self.assertFalse(receipt["ok"])

    def test_interrupted_stop(self):
        o = self.o
        o._rodecaster_midi_active = o._cameras_started_in_session = True
        o._persist_session_flags()
        saved, release = threading.Event(), threading.Event()
        def midi():
            release.wait(5)
            return {"ok": True}
        def camera(*args, **kwargs):
            saved.set()
            return {"ok": True}
        o._send_midi_toggle = midi
        with patch("studio_orchestrator._http_json", side_effect=camera), ThreadPoolExecutor(1) as pool:
            f = pool.submit(o.stop)
            try:
                self.assertTrue(saved.wait(2))
                fresh = self.open()
                self.assertEqual(fresh.status().get("midi", {}).get("state"), "unknown")
                fresh._send_midi_toggle = MagicMock()
                self.assertFalse(fresh.stop()["ok"])
                fresh._send_midi_toggle.assert_not_called()
            finally:
                release.set()
            f.result()

    def test_no_blind_retry(self):
        self.o._send_midi_toggle = MagicMock(return_value={"ok": False, "error": "timeout"})
        self.o.record(skip_cameras=True)
        self.assertFalse(self.o.stop()["ok"])
        self.o._send_midi_toggle.assert_called_once()
        self.assertFalse(self.o.bridge.recording)
        fresh = self.open()
        self.assertEqual(fresh.status()["midi"]["state"], "unknown")
        fresh.reconcile_midi(False, "operator checked timer", fresh.status()["takeId"])
        self.assertEqual(self.open().status()["midi"]["state"], "idle")

    def test_power_race(self):
        b = bridge_with(StartApi(starts_despite_error=True))
        b._start_recording_watchdog = lambda: None
        o = b.orchestrator = StudioOrchestrator(b)
        o._power_kasa = MagicMock(return_value={"ok": True})
        o._inspect_just_in_process = lambda: {"running": False}
        def race(*args, **kwargs):
            b.start_recording()
            return {"state": {"recording": False, "ingest_running": False, "record_action_running": False}}
        with patch("studio_orchestrator._http_json", side_effect=race):
            with self.assertRaises(RuntimeError):
                o.cams_off()
        o._power_kasa.assert_not_called()
        self.assertFalse(b.recording)

    def test_usb_and_capture(self):
        for present in (False, True):
            b = bridge_with(StartApi(starts_despite_error=True))
            del b.prepare
            b._start_recording_watchdog = lambda: None
            b.auto_post_record = b.require_all = True
            b.source_root = self.root
            b.status = lambda: dict(storageReport={"ok": True}, allChannels=b.requested_names,
                                    activeChannels=b.requested_names, postRecordReadiness={"ok": True})
            b.audio_backup = MagicMock()
            b.audio_backup.detect_device.return_value = "device" if present else None
            b.audio_backup.start.return_value = False
            with self.assertRaises(RuntimeError):
                b.start_recording()
            self.assertFalse(b.api.recording)

    def test_unknown_power_and_queued(self):
        self.o._power_kasa = MagicMock(return_value={"ok": True})
        self.o._quit_just_in = MagicMock(return_value={"ok": True})
        for snapshot in ({"state": {}}, ConnectionRefusedError(), {"state": {"recording": False}}):
            with patch("studio_orchestrator._http_json", side_effect=[snapshot]):
                with self.assertRaises(RuntimeError):
                    self.o.cams_off()
        self.o.bridge.post_status = {"state": "queued"}
        self.assertTrue(self.o._is_just_in_protected())
        self.o._power_kasa.assert_not_called()

    def test_diagnostic_limit(self):
        r = ingest._run_cancellable([sys.executable, "-c", "import sys;sys.stderr.write('X'*16777216)"])
        self.assertEqual(r.returncode, 0)
        self.assertLessEqual(len(r.stderr), 65536)

    def test_status_deadline(self):
        b = bridge_with(StartApi(starts_despite_error=True))
        b.api = MagicMock()
        b.api.all_channels.side_effect = lambda: time.sleep(1.2) or []
        b.storage_manager.report = b.storage_manager._state = lambda: {}
        b.local_only, b.backup_root = False, None
        b.source_root = b.delivery_root = b.proxy_working_root = b.proxy_delivery_root = self.root
        b._post_readiness = b._post_record_summary = b._no_camera_action_status = lambda: {}
        b._audio_backup_status = b._recording_health_status = lambda: {}
        b.failed_stop_recovery_status = lambda **kw: {}
        t = time.monotonic()
        result = Bridge.status(b)
        self.assertLess(time.monotonic() - t, 1)
        self.assertTrue(result["stale"])
