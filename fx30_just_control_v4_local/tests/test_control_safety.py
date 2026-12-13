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

    def test_command_replay_and_stale_stop(self):
        o = self.o
        o.enabled = True
        o._send_midi_toggle = MagicMock(return_value={"ok": True})
        def start():
            return o.record(skip_cameras=True)
        one = o.command("/studio/record", {"commandId": "one"}, start)
        self.assertEqual(one, o.command("/studio/record", {"commandId": "one"}, start))
        o.command("/studio/stop", {"commandId": "two", "takeId": one["takeId"]}, o.stop)
        o.command("/studio/record", {"commandId": "three"}, start)
        with self.assertRaises(RuntimeError):
            o.command("/studio/stop", {"commandId": "four", "takeId": one["takeId"]}, o.stop)
        self.assertTrue(o.bridge.recording)
        self.assertEqual(o._send_midi_toggle.call_count, 3)

    def test_write_failure_blocks_dispatch(self):
        self.o._send_midi_toggle = MagicMock()
        with patch("storage_manager.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(RuntimeError):
                self.o.record(skip_cameras=True)
        self.assertTrue(self.o.status()["criticalError"])
        self.o._send_midi_toggle.assert_not_called()
        self.assertFalse(self.o.bridge.recording)

    def test_crash_boundaries_in_child(self):
        import subprocess
        script = """
import sys, os
from pathlib import Path
from storage_manager import StorageManager
from studio_orchestrator import StudioOrchestrator
from test_property_bugs_b1_b15 import _MockBridgeForProps
folder, action, cut = sys.argv[1:]
p = Path(folder)
b = _MockBridgeForProps()
sm = b.storage_manager = StorageManager({'storagePolicy':{'stateFile':str(p/'state.json')}})
o = StudioOrchestrator(b)
o._take_id = 'test'
o._rodecaster_midi_active = action == 'stop'
o._persist_session_flags()
update = sm.update_state_key
def crash(point):
    if cut == point: os._exit(71)
def save(key, value):
    stage = 'intent' if value['midi']['dispatch']=='pending' else 'outcome'
    crash('before-'+stage)
    update(key, value)
    crash('after-'+stage)
def send():
    crash('before-send')
    (p/'sent').write_text('one')
    crash('after-send')
    return {'ok':True}
sm.update_state_key = save
o._send_midi_toggle = send
o._midi_dispatch(action)
"""
        for action in ("start", "stop"):
            for stage in ("intent", "send", "outcome"):
                for edge in ("before", "after"):
                    cut = edge + "-" + stage
                    with self.subTest(action=action, cut=cut):
                        (self.root / "state.json").unlink(missing_ok=True)
                        (self.root / "sent").unlink(missing_ok=True)
                        child = subprocess.run([sys.executable, "-c", script, self.root, action, cut], timeout=5)
                        self.assertEqual(child.returncode, 71)
                        sent = cut in {"after-send", "before-outcome", "after-outcome"}
                        self.assertEqual((self.root / "sent").exists(), sent)
                        fresh = self.open()
                        fresh._send_midi_toggle = MagicMock()
                        if not ((action == "start" and cut == "before-intent") or
                                (action == "stop" and cut == "after-outcome")):
                            self.assertTrue(fresh.status()["reconciliationRequired"])
                        fresh.stop()
                        fresh._send_midi_toggle.assert_not_called()

    def test_both_worker_orders(self):
        from control_fakes import Cameras
        for first in ("fx30", "midi"):
            o = self.open()
            camera = Cameras()
            saved = threading.Event()
            original = o.bridge.storage_manager.update_state_key
            def capture(k, v):
                original(k, v)
                if (v["midi"].get("dispatch") == "accepted" and first == "midi" or
                        set(v["cameras"].values()) == {"recording"} and first == "fx30"):
                    saved.set()
            o.bridge.storage_manager.update_state_key = capture
            def fake_http(url, **kw):
                if first == "midi" and url.endswith("/start"):
                    self.assertTrue(saved.wait(2))
                return camera(url, **kw)
            def midi():
                if first == "fx30":
                    self.assertTrue(saved.wait(2))
                return {"ok": True}
            o._send_midi_toggle = midi
            with patch("studio_orchestrator._http_json", side_effect=fake_http):
                self.assertTrue(o.record()["ok"])
                self.assertTrue(saved.is_set())
                restored = self.open().status()
                self.assertTrue(restored["camerasStarted"])
                self.assertTrue(restored["reconciliationRequired"])
                self.assertTrue(o.stop()["ok"])

    def test_stalled_child_deadline(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            ingest._run_cancellable([sys.executable, "-c", "import time;time.sleep(15)"], stall_seconds=.15)
        self.assertLess(time.monotonic() - started, 3)

    def test_vdsp_only_reads_doubles(self):
        from array import array
        import sync_checker as sc
        fake = [MagicMock() for _ in range(6)]
        with patch.object(sc, "_VDSP", fake):
            self.assertEqual(sc._mean_square(array("h", [1, 3])), 5)
            fake[3].assert_not_called()

    def test_stale_snapshot_single_refresh(self):
        b = bridge_with(StartApi(True))
        gate = threading.Event()
        b._collect_status = MagicMock(side_effect=lambda: gate.wait(2) or {})
        try:
            with ThreadPoolExecutor(8) as workers:
                results = list(workers.map(lambda _: b.status(), range(24)))
            self.assertTrue(all(r["stale"] and not r["ok"] for r in results))
            b._collect_status.assert_called_once()
        finally:
            gate.set()

    def test_just_in_requires_boolean_evidence(self):
        b = bridge_with(MagicMock())
        for payload in ({}, {"rec": None}, {"rec": "false"}, {"rec": 0}):
            b.api.recording_status.return_value = payload
            b.api.recording_paths.return_value = {"paths": []}
            self.assertIsNot(b._recording_stopped("Channel1", attempts=1), True)
            self.assertFalse(b._recording_started("Channel1", attempts=1))
        b.api.recording_status.return_value = {"rec": False}
        b.api.recording_paths.return_value = {}
        self.assertIsNot(b._recording_stopped("Channel1", attempts=1), True)

    def test_previous_camera_take_after_no_sony(self):
        from control_fakes import Cameras
        o = self.o
        fake = Cameras()
        camera_ids = []
        def peer(url, **kwargs):
            response = fake(url, **kwargs)
            if url.endswith("/stop"):
                camera_ids.append(kwargs["payload"]["takeId"])
                if len(camera_ids) == 1:
                    fake.outcome["cameras"]["b"] = "unknown"
            return response
        o._send_midi_toggle = lambda: {"ok": True}
        with patch("studio_orchestrator._http_json", side_effect=peer):
            self.assertTrue(o.record()["ok"])
            first = o.status()["takeId"]
            self.assertFalse(o.stop()["ok"])
            self.assertTrue(o.record(skip_cameras=True)["ok"])
            self.assertTrue(o.status()["camerasStarted"])
            self.assertTrue(o.stop()["ok"])
            self.assertEqual(camera_ids, [first, first])

    def test_fx_card_gate(self):
        from control_fakes import Cameras
        o = self.o
        fake = Cameras()
        o.bridge.config = {}
        o._send_midi_toggle = lambda: {"ok": True}
        good = dict(ok=True, recording=False, remainingTimeUnit="minutes",
                    stale=False, checkedAt=time.time(), slots=[{"remainingMinutes": 600}])
        def peer(url, **kw):
            data = fake(url, **kw)
            if url.endswith("/status"):
                data["cardStatus"] = dict.fromkeys("abc", good)
                data["cardStatus"]["b"] = case
            return data
        with patch("studio_orchestrator._http_json", side_effect=peer):
            for case in [{}, dict(good, stale=True), dict(good, recording=True),
                         dict(good, slots=[dict(remainingMinutes=1)]), dict(good, checkedAt=0)]:
                with self.assertRaises(RuntimeError):
                    o.record()
                self.assertFalse(o.bridge.recording)
            case = good
            self.assertTrue(o.record()["ok"])
            self.assertTrue(o.stop()["ok"])

    def test_no_sony_does_not_skip_ndi(self):
        o = self.o
        o.zowie_enabled = True
        o._run_zowie_check = MagicMock(return_value={"ok": False, "error": "HD"})
        o._send_midi_toggle = MagicMock(return_value={"ok": True})
        with self.assertRaises(RuntimeError):
            o.record(skip_cameras=True)
        o._send_midi_toggle.assert_not_called()

    def test_rejects_coerced_requests(self):
        self.o.enabled = True
        for key, value in [("skipCameras", "false"), ("deferUpload", 1), ("synchronous", "no")]:
            with self.assertRaises(ValueError):
                self.o.command("/studio/record", {key: value}, lambda: self.fail("coerced flag"))
