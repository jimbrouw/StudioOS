#!/usr/bin/env python3
"""Property-based regression suite covering all 15 production incidents (B1-B15).

Zero third-party dependencies (pure Python stdlib + unittest) so this entire
property suite runs automatically inside scripts/deploy_mac_mini.sh on every
California Mac Mini deployment.
"""

from __future__ import annotations

import errno
import os
import random
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from test_delivery_events import complete
from control_fakes import Cameras, IDLE
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from audio_backup import AudioBackupRecorder
from email_notifier import EmailNotifier
from ingest import copy_verified, movie_files
from retention import prune_verified_local_media
from studio_orchestrator import StudioOrchestrator, parse_duplicate_subnet_routes
from v4_bridge import Bridge


class _MockBridgeForProps:
    """Test double that matches real v4_bridge.Bridge attributes (including post_status)."""

    def __init__(self):
        self.recording = False
        self.post_status = {"state": "idle"}
        self.obs_host = "127.0.0.1"
        self.obs_port = 4455
        self.obs_timeout = 1.0
        self.obs_password = None
        self.api = MagicMock()
        self.api.all_channels.return_value = ["Channel1", "Channel2", "Channel3"]
        self.rodecaster_usb_detected = True
        self.confirm_calls: list[tuple[float, str]] = []
        self.fail_start = False
        self.fail_stop = False
        self.start_calls = 0
        self.stop_calls = 0

    def prepare(self):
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
            raise RuntimeError("Injected V4 start failure")
        self.recording = True
        return {"ok": True, "action": "start", "channels": ["Channel1", "Channel2", "Channel3"]}

    def stop_recording(self):
        self.stop_calls += 1
        if self.fail_stop:
            raise RuntimeError("Injected V4 stop failure")
        self.recording = False
        return {"ok": True, "action": "stop", "channels": ["Channel1", "Channel2", "Channel3"]}


class ProductionBugPropertyTests(unittest.TestCase):
    """Randomized property tests for production bugs B1 through B15."""

    # ------------------------------------------------------------------
    # B1 & B3: Truncated camera recordings must never produce green status
    # ------------------------------------------------------------------
    def test_b1_b3_truncated_camera_duration_property(self):
        rng = random.Random(1013)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for trial in range(100):
                bridge = Bridge.__new__(Bridge)
                bridge.source_root = root
                bridge.sync_check_enabled = True
                bridge.sync_expected_fps = None
                bridge.sync_expected_sample_rate = 48000
                bridge._persist_runtime_state = lambda *_a, **_kw: None

                has_audio = rng.choice([True, True, False])
                if has_audio:
                    audio_kind = rng.choice(["normal", "normal", "short", "unreadable"])
                    if audio_kind == "normal":
                        audio_sec = round(rng.uniform(8.5, 3600.0), 2)
                    elif audio_kind == "short":
                        audio_sec = round(rng.uniform(0.5, 7.5), 2)
                    else:
                        audio_sec = None
                else:
                    audio_sec = None
                base_cam = audio_sec if audio_sec is not None else round(rng.uniform(10.0, 3600.0), 2)
                cam_durs = []
                for _ in range(3):
                    if rng.random() < 0.35:
                        # Inject truncated camera
                        cam_durs.append(round(rng.uniform(0.5, max(0.6, base_cam * 0.5)), 2))
                    else:
                        cam_durs.append(max(.1, round(base_cam + rng.uniform(-1.5, 1.5), 2)))

                files_map = {}
                cam_paths = []
                for idx, dur in enumerate(cam_durs, 1):
                    p = root / f"t{trial}_Channel{idx}.mov"
                    cam_paths.append(p)
                    files_map[str(p)] = {
                        "has_video": True,
                        "has_audio": True,
                        "duration_sec": dur,
                        "video_fps_float": 29.97,
                        "audio_sample_rate": 48000,
                    }
                ref_path = None
                if has_audio:
                    ref_path = str(root / f"t{trial}_main.wav")
                    files_map[ref_path] = {
                        "has_video": False,
                        "has_audio": True,
                        "duration_sec": audio_sec,
                        "video_fps_float": None,
                        "audio_sample_rate": 48000,
                    }

                fake_sync = {"ok": True, "warnings": [], "files": files_map, "offsets": {}}
                job = {
                    "local_take_dir": str(root / "TAKES" / f"take_{trial}"),
                    "audio_backup": {"ok": True, "file_path": ref_path} if has_audio else None,
                }
                with patch("v4_bridge.check_take_sync", return_value=fake_sync):
                    res = bridge._check_take_sync(job, cam_paths)

                expected_ref = max([*cam_durs, audio_sec or 0])
                limit = max(4.0, expected_ref * 0.08)
                should_truncate = any(expected_ref - d > limit for d in cam_durs)
                if should_truncate:
                    self.assertTrue(res.get("truncated_cameras"), f"Trial {trial}: missed truncation audio={audio_sec} cams={cam_durs}")
                    self.assertFalse(res["ok"])
                else:
                    self.assertEqual(res.get("truncated_cameras", []), [], f"Trial {trial}: false truncation audio={audio_sec} cams={cam_durs}")

    # ------------------------------------------------------------------
    # B2: movie_files() must NEVER return any path inside root/TAKES/
    # ------------------------------------------------------------------
    def test_b2_movie_files_never_returns_takes_subtree_property(self):
        rng = random.Random(2002)
        exts = {".mov", ".mp4", ".mxf", ".wav"}
        for trial in range(40):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                expected_valid: set[Path] = set()
                # Create random files inside TAKES (must NEVER be returned)
                for i in range(rng.randint(3, 15)):
                    depth = rng.randint(1, 3)
                    sub = root / "TAKES"
                    for d in range(depth):
                        sub = sub / f"dir_{rng.randint(0, 3)}_{d}"
                    sub.mkdir(parents=True, exist_ok=True)
                    ext = rng.choice(list(exts))
                    (sub / f"take_{i}{ext}").write_bytes(b"audio-or-take")

                # Create random files outside TAKES (eligible if matching ext and non-hidden)
                for i in range(rng.randint(0, 12)):
                    sub = root if rng.random() < 0.6 else root / f"cam_{rng.randint(1, 3)}"
                    sub.mkdir(parents=True, exist_ok=True)
                    ext = rng.choice([".mov", ".mp4", ".mxf", ".txt", ".json"])
                    hidden = rng.random() < 0.25
                    fname = f"._hidden_{i}{ext}" if hidden else f"clip_{i}{ext}"
                    p = sub / fname
                    p.write_bytes(b"video")
                    mtime = 1_700_000_000 + rng.randint(0, 10000)
                    os.utime(p, (mtime, mtime))
                    if not hidden and ext in exts:
                        expected_valid.add(p.resolve())

                found = movie_files(root, exts)
                found_resolved = {p.resolve() for p in found}
                takes_resolved = (root / "TAKES").resolve()
                for p in found:
                    self.assertFalse(p.resolve().is_relative_to(takes_resolved), f"Leaked TAKES file: {p}")
                    self.assertFalse(p.name.startswith("._"), f"Leaked AppleDouble file: {p}")
                self.assertEqual(found_resolved, expected_valid)
                mtimes = [p.stat().st_mtime for p in found]
                self.assertEqual(mtimes, sorted(mtimes))

    # ------------------------------------------------------------------
    # B4 & I5: Retention must NEVER delete recent, unmatched, or protected files
    # ------------------------------------------------------------------
    def test_b4_i5_retention_zero_data_loss_property(self):
        rng = random.Random(4004)
        now = 1_800_000_000.0
        for trial in range(40):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src = root / "src"
                dst = root / "lucid_masters"
                audio_dst = root / "lucid_audio"
                src.mkdir()
                dst.mkdir()
                audio_dst.mkdir()

                retain_days = rng.choice([0.0, 7.0, 14.0])
                dry_run = rng.choice([True, False])
                protected: set[Path] = set()
                must_survive: set[Path] = set()
                must_delete: set[Path] = set()

                for i in range(rng.randint(2, 10)):
                    age_days = rng.choice([0.1, retain_days - 0.5, retain_days + 0.5, 30.0])
                    age_days = max(0.0, age_days)
                    size = rng.choice([0, 128, 1024, 4096])
                    p = src / f"clip_{i}.mov"
                    p.write_bytes(b"X" * size)
                    mtime = now - age_days * 86400.0
                    os.utime(p, (mtime, mtime))

                    match_kind = rng.choice(["exact", "mismatch", "missing"])
                    if match_kind == "exact" and size > 0:
                        (dst / p.name).write_bytes(b"X" * size)
                    elif match_kind == "mismatch":
                        (dst / p.name).write_bytes(b"X" * max(1, size // 2))

                    is_prot = rng.random() < 0.25
                    if is_prot:
                        protected.add(p)

                    eligible = (
                        not dry_run
                        and not is_prot
                        and mtime <= (now - retain_days * 86400.0)
                        and size > 0
                        and match_kind == "exact"
                    )
                    if eligible:
                        must_delete.add(p)
                    else:
                        must_survive.add(p)

                # Also test nested WAV and unexpected .mov inside TAKES
                take_nested = src / "TAKES" / "take_nested"
                (take_nested / "sub").mkdir(parents=True)
                nested_wav = take_nested / "sub" / "main_mix.wav"
                nested_wav.write_bytes(b"W" * 512)
                old_mtime = now - 30 * 86400.0
                os.utime(nested_wav, (old_mtime, old_mtime))
                # Place flat (wrong relative path!) on remote -> MUST NOT delete!
                (audio_dst / "take_nested").mkdir()
                (audio_dst / "take_nested" / "main_mix.wav").write_bytes(b"W" * 512)
                must_survive.add(nested_wav)

                take_mixed = src / "TAKES" / "take_mixed"
                take_mixed.mkdir(parents=True)
                w = take_mixed / "main_mix.wav"
                w.write_bytes(b"W" * 512)
                m = take_mixed / "rogue.mov"
                m.write_bytes(b"M" * 512)
                os.utime(w, (old_mtime, old_mtime))
                os.utime(m, (old_mtime, old_mtime))
                (audio_dst / "take_mixed").mkdir()
                (audio_dst / "take_mixed" / "main_mix.wav").write_bytes(b"W" * 512)
                must_survive.add(m)

                res = prune_verified_local_media(
                    src,
                    dst,
                    audio_delivery_root=audio_dst,
                    retain_days=retain_days,
                    dry_run=dry_run,
                    now=now,
                    protected_paths=protected,
                    verify_durable=lambda f, d: f.read_bytes() == d.read_bytes(),
                )
                self.assertTrue(res["ok"])
                for p in must_survive:
                    self.assertTrue(p.exists(), f"Trial {trial}: DATA LOSS! Deleted {p}")
                for p in must_delete:
                    self.assertFalse(p.exists(), f"Trial {trial}: Failed to prune verified aged {p}")

    # ------------------------------------------------------------------
    # B5: Cloud copy skips readback hash above limit, hashes <= limit, rejects truncation
    # ------------------------------------------------------------------
    def test_b5_cloud_copy_bounded_io_property(self):
        rng = random.Random(5005)
        limit = 1024
        for trial in range(25):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src = root / "src"
                dst = root / "cloud"
                src.mkdir()
                size = rng.choice([64, 512, 1024, 1025, 4096, 8192])
                clip = src / f"f_{trial}.mov"
                payload = bytes(rng.getrandbits(8) for _ in range(size))
                clip.write_bytes(payload)

                if size > limit:
                    with patch("ingest._is_external_or_cloud_volume", return_value=True), \
                            patch("ingest.sha256", side_effect=AssertionError("Must not read back cloud file > limit")):
                        receipts = copy_verified([clip], src, dst, cloud_readback_limit_bytes=limit)
                    self.assertEqual(receipts[0]["verification"], "size-fsync-cloud")
                else:
                    with patch("ingest._is_external_or_cloud_volume", return_value=True):
                        receipts = copy_verified([clip], src, dst, cloud_readback_limit_bytes=limit)
                    self.assertEqual(receipts[0]["verification"], "sha256")
                self.assertTrue(receipts[0]["verified"])
                self.assertEqual((dst / clip.name).read_bytes(), payload)

    # ------------------------------------------------------------------
    # B6: Email deduplication & single-owner enforcement
    # ------------------------------------------------------------------
    def test_b6_email_deduplication_property(self):
        rng = random.Random(6006)
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "email-state.json"
            notifier = EmailNotifier({
                "email": {
                    "enabled": True,
                    "provider": "resend",
                    "from": "studio@example.com",
                    "to": ["team@example.com"],
                    "stateFile": str(state_file),
                }
            })
            sent_jobs: list[str] = []
            sent_alerts: list[str] = []

            def fake_resend(_cfg, subject, _text, _html, **_kw):
                if "alert" in subject.lower():
                    sent_alerts.append(subject)
                else:
                    sent_jobs.append(subject)
                return {"ok": True, "provider": "resend"}

            with patch("email_notifier.send_resend_message", side_effect=fake_resend):
                for _ in range(30):
                    job_id = rng.choice(["job-A", "job-B"])
                    local_only = rng.choice([True, False])
                    notifier = EmailNotifier({"email": {"enabled": True, "stateFile": str(state_file)}})
                    notifier.notify_post_record_complete(
                        job_id, complete(job_id),
                        local_only=local_only,
                        delivery_provider="LucidLink",
                    )
                    notifier.notify_alert("watchdog", "StudioOS alert: drop", ["Channel1 stopped"])

            self.assertEqual(len(sent_jobs), 2)
            self.assertEqual(len(sent_alerts), 1)

    # ------------------------------------------------------------------
    # B7: Duplicate subnet route detector on 192.168.50.0/24
    # ------------------------------------------------------------------
    def test_b7_duplicate_subnet_route_detection_property(self):
        rng = random.Random(7007)
        for _ in range(100):
            ifaces = rng.sample(["vlan0", "en1", "en0", "en8", "utun0"], k=rng.randint(1, 4))
            lines = ["Routing tables", "Internet:", "Destination        Gateway            Flags        Netif Expire"]
            subnet_ifaces = set()
            for iface in ifaces:
                if rng.random() < 0.5:
                    dest = rng.choice(["192.168.50", "192.168.50/24", "192.168.50.118"])
                    gw = f"link#{rng.randint(1, 20)}"
                    lines.append(f"{dest:18s} {gw:18s} UCS          {iface}")
                    subnet_ifaces.add(iface)
                else:
                    lines.append(f"192.168.0/24       link#5             UCS          {iface}")
            detected = parse_duplicate_subnet_routes("\n".join(lines), "192.168.50")
            if len(subnet_ifaces) > 1:
                self.assertEqual(detected, sorted(subnet_ifaces))
            else:
                self.assertEqual(detected, [])

    # ------------------------------------------------------------------
    # B8: Silent-zero TCC Microphone fault surfaced distinctly from device-missing
    # ------------------------------------------------------------------
    def test_b8_tcc_silent_zero_detection_property(self):
        rng = random.Random(8008)
        for _ in range(100):
            rec = AudioBackupRecorder(backend="coreaudio")
            rec.device_found = rng.choice([True, False])
            is_monitoring = rng.choice([True, False])
            is_stale = rng.choice([True, False])
            elapsed = rng.uniform(0.0, 10.0)
            all_zero = rng.choice([True, False])

            if is_monitoring:
                proc = MagicMock()
                proc.poll.return_value = None
                rec.monitor_process = proc

            meters = []
            for key, label, idx in rec._meter_channel_map():
                db = -96.0 if all_zero else round(rng.uniform(-45.0, -3.0), 1)
                meters.append({"key": key, "label": label, "channel_index": idx, "peak_db": db, "rms_db": db, "clipping": False})

            rec._live_levels = {
                "updated_monotonic": time.monotonic() - (5.0 if is_stale else 0.05),
                "elapsed_sec": elapsed,
                "dropped_frames": 0,
                "meters": meters,
            }
            levels = rec.live_levels(auto_monitor=False)
            expected = bool(rec.device_found and is_monitoring and not is_stale and elapsed >= 2.0 and all_zero)
            self.assertEqual(levels["tcc_silent_zero_suspect"], expected)

    # ------------------------------------------------------------------
    # B9 & I1: Stateful randomized MIDI CC17 toggle parity & non-wedging stop
    # ------------------------------------------------------------------
    def test_b9_i1_rodecaster_midi_parity_stateful_property(self):
        rng = random.Random(9009)
        for seq in range(30):
            bridge = _MockBridgeForProps()
            orch = StudioOrchestrator(
                bridge,
                {
                    "orchestrator": {
                        "enabled": True,
                        "quitJustInAfterStopSeconds": 0,
                        "justInGuardEnabled": False,
                        "studioIdleAutoShutdownMinutes": 0,
                        "kasa": {"cameraPlugs": ["192.168.50.113"]},
                        "rodecasterMidi": {"enabled": True, "cc": 17},
                        "obs": {"enabled": False},
                        "zowie": {"enabled": False},
                    }
                },
            )
            hardware_midi_toggles = 0
            fail_midi_pre_send = False

            def fake_midi(**_kwargs):
                nonlocal hardware_midi_toggles
                if fail_midi_pre_send:
                    return {"ok": False, "sent": False, "error": "No matching CoreMIDI destination found"}
                hardware_midi_toggles += 1
                return {"ok": True, "cc": 17}

            with patch.object(orch, "_power_kasa", return_value={"ok": True}), \
                    patch.object(orch, "_ensure_just_in_ready", return_value=True), \
                    patch.object(orch, "_check_fx30_warm", return_value={"ok": True}), \
                    patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                    patch("studio_orchestrator._http_json", side_effect=Cameras()), \
                    patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi):
                for _step in range(25):
                    op = rng.choice(["arm", "record", "record_skip", "stop", "double_stop", "cams_off"])
                    bridge.fail_start = rng.random() < 0.2
                    bridge.fail_stop = rng.random() < 0.2
                    fail_midi_pre_send = rng.random() < 0.15

                    try:
                        if op == "arm":
                            orch.arm(skip_cameras=rng.choice([True, False]), synchronous=True)
                        elif op == "record":
                            orch.record(skip_cameras=False)
                        elif op == "record_skip":
                            orch.record(skip_cameras=True)
                        elif op == "stop":
                            orch.stop()
                        elif op == "double_stop":
                            orch.stop()
                            orch.stop()
                        elif op == "cams_off":
                            orch.cams_off()
                    except RuntimeError:
                        pass

                    st = orch.status()
                    # Core I1 invariant: hardware MIDI toggle parity ALWAYS matches rodecasterMidiActive!
                    self.assertEqual(
                        st["rodecasterMidiActive"],
                        (hardware_midi_toggles % 2 == 1),
                        f"Seq {seq} step {_step} op={op}: parity violation toggles={hardware_midi_toggles} active={st['rodecasterMidiActive']}",
                    )
                    # Orchestrator must NEVER remain stuck in transient stopping/starting/shutting_down!
                    self.assertNotIn(st["state"], {"stopping", "starting", "shutting_down"})

                # Clean final stop with healthy bridge/MIDI must always restore EVEN parity!
                bridge.fail_stop = False
                fail_midi_pre_send = False
                orch.stop()
                self.assertEqual(hardware_midi_toggles % 2, 0)
                self.assertFalse(orch.status()["rodecasterMidiActive"])

    # ------------------------------------------------------------------
    # B10: Watchdog stop-race & 2-consecutive-drop property
    # ------------------------------------------------------------------
    def test_b10_watchdog_stop_race_property(self):
        rng = random.Random(1010)
        for trial in range(40):
            bridge = Bridge.__new__(Bridge)
            bridge.recorder_mode = "just-in"
            bridge.channels = [{"name": "Channel1"}, {"name": "Channel2"}, {"name": "Channel3"}]
            bridge.recording = True
            bridge._stopping_recording = False
            bridge.session_started_at = 1_700_000_000.0
            bridge.recording_watchdog_drop_threshold = 2
            bridge.recording_watchdog_api_failures_threshold = 2
            bridge._watchdog_consecutive_api_errors = 0
            bridge._watchdog_channel_drop_counts = {}
            bridge._watchdog_alert_sent = False
            bridge.recording_health = {"ok": True, "state": "healthy", "alerts": []}
            bridge.audio_backup = None
            bridge.mac_notifications = False
            bridge.email_notifier = MagicMock()

            api = MagicMock()
            bridge.api = api

            # Single transient drop followed by recovery OR stop must NEVER alert.
            stop_race = rng.choice([True, False])
            api.recording_status.side_effect = lambda name: {"rec": False if name == "Channel2" else True}
            api.recording_paths.return_value = {"paths": []}
            bridge._check_recording_health_once()
            self.assertEqual(bridge.recording_health["state"], "healthy")
            bridge.email_notifier.notify_alert.assert_not_called()

            if stop_race:
                # Normal STOP sets _stopping_recording=True; late tick must transition to idle and NEVER alert!
                entered, release = threading.Event(), threading.Event()
                def blocked(name):
                    entered.set()
                    release.wait(2)
                    return {"rec": False}
                api.recording_status.side_effect = blocked
                with ThreadPoolExecutor(1) as pool:
                    tick = pool.submit(bridge._check_recording_health_once)
                    self.assertTrue(entered.wait(1))
                    bridge._stopping_recording = True
                    release.set()
                    tick.result(timeout=2)
                bridge._check_recording_health_once()
                self.assertEqual(bridge.recording_health["state"], "idle")
                bridge.email_notifier.notify_alert.assert_not_called()
            else:
                # Genuine 2nd consecutive drop while still recording MUST alert exactly once!
                bridge._check_recording_health_once()
                self.assertEqual(bridge.recording_health["state"], "alert")
                self.assertEqual(bridge.email_notifier.notify_alert.call_count, 1)
                # 3rd tick must not duplicate email
                bridge._check_recording_health_once()
                self.assertEqual(bridge.email_notifier.notify_alert.call_count, 1)

    # ------------------------------------------------------------------
    # B11: ARM strictly orders FX30 + Zowie (parallel!) BEFORE Just In Mac
    # ------------------------------------------------------------------
    def test_b11_arm_strict_ordering_and_parallel_fx30_zowie_property(self):
        bridge = _MockBridgeForProps()
        orch = StudioOrchestrator(
            bridge,
            {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                    "zowie": {"enabled": True},
                }
            },
        )
        events: list[tuple[str, float]] = []
        active_lock = threading.Lock()
        active_count = 0
        max_parallel = 0

        def fake_fx30(**_kw):
            nonlocal active_count, max_parallel
            with active_lock:
                active_count += 1
                max_parallel = max(max_parallel, active_count)
                events.append(("fx30_start", time.monotonic()))
            time.sleep(0.05)
            with active_lock:
                events.append(("fx30_end", time.monotonic()))
                active_count -= 1
            return {"ok": True}

        def fake_zowie(*, fix: bool):
            nonlocal active_count, max_parallel
            with active_lock:
                active_count += 1
                max_parallel = max(max_parallel, active_count)
                events.append(("zowie_start", time.monotonic()))
            time.sleep(0.05)
            with active_lock:
                events.append(("zowie_end", time.monotonic()))
                active_count -= 1
            return {"ok": True, "devices": []}

        def fake_justin(**_kw):
            events.append(("justin_start", time.monotonic()))
            return True

        with patch.object(orch, "_power_kasa", return_value={"ok": True}), \
                patch.object(orch, "_check_fx30_warm", side_effect=fake_fx30), \
                patch.object(orch, "_run_zowie_check", side_effect=fake_zowie), \
                patch.object(orch, "_ensure_just_in_ready", side_effect=fake_justin):
            res = orch.arm(skip_cameras=False, synchronous=True)

        self.assertTrue(res["ok"])
        self.assertEqual(max_parallel, 2, "FX30 warm and Zowie 4K should run in parallel")
        ts = dict(events)
        self.assertLessEqual(ts["fx30_end"], ts["justin_start"])
        self.assertLessEqual(ts["zowie_end"], ts["justin_start"])

    # ------------------------------------------------------------------
    # B12 & I3: Real Bridge.post_status wiring — LucidLink survival & waiting_for_files guard
    # ------------------------------------------------------------------
    def test_b12_i3_cams_off_real_post_status_wiring_property(self):
        post_states = [
            "idle", "queued", "waiting_for_files", "creating_proxies",
            "copying_proxies", "copying_audio", "copying_masters",
            "complete", "failed", "attention", "cancelled",
        ]
        for pstate in post_states:
            with self.subTest(post_status=pstate):
                bridge = _MockBridgeForProps()
                bridge.post_status = {"state": pstate}
                orch = StudioOrchestrator(
                    bridge,
                    {
                        "orchestrator": {
                            "enabled": True,
                            "quitJustInAfterStopSeconds": 0,
                            "justInGuardEnabled": False,
                            "studioIdleAutoShutdownMinutes": 0,
                            "kasa": {"cameraPlugs": ["192.168.50.113"]},
                        }
                    },
                )
                with patch("studio_orchestrator._http_json", side_effect=Cameras()), \
                        patch.object(orch, "_quit_just_in", return_value={"ok": True}) as mock_quit, \
                        patch.object(orch, "_power_kasa", return_value={"ok": True}):
                    if pstate in {"queued", "waiting_for_files"}:
                        with self.assertRaisesRegex(RuntimeError, "protected"):
                            orch.cams_off()
                        mock_quit.assert_not_called()
                        orch._power_kasa.assert_not_called()
                        continue
                    res = orch.cams_off()

                self.assertTrue(res["ok"])
                expected_active = pstate in {
                    "queued", "waiting_for_files", "creating_proxies",
                    "copying_proxies", "copying_audio", "copying_masters",
                }
                self.assertEqual(res["lucidLinkContinuing"], expected_active)
                mock_quit.assert_called_once()

    # ------------------------------------------------------------------
    # B13 & I4: Just In guard TOCTOU safety & bounded memory/idle eviction
    # ------------------------------------------------------------------
    def test_b13_i4_just_in_guard_toctou_and_bounds_property(self):
        rng = random.Random(1313)
        for _ in range(60):
            bridge = _MockBridgeForProps()
            orch = StudioOrchestrator(
                bridge,
                {
                    "orchestrator": {
                        "enabled": True,
                        "justInGuardEnabled": False,
                        "justInMaxIdleMemoryMB": 6144,
                        "justInMaxIdleMinutes": 20,
                        "studioIdleAutoShutdownMinutes": 0,
                    }
                },
            )
            orch_state = rng.choice(["standby", "armed", "arming", "starting", "recording", "stopping"])
            bridge.recording = rng.choice([True, False])
            post_state = rng.choice(["idle", "waiting_for_files", "copying_masters"])
            bridge.post_status = {"state": post_state}
            orch._set_state(orch_state, orch_state, "test")
            rss_mb = rng.uniform(500.0, 12000.0)

            protected = bool(
                bridge.recording
                or orch_state in {"arming", "starting", "recording", "stopping"}
                or post_state == "waiting_for_files"
            )
            with patch.object(orch, "_inspect_just_in_process", return_value={"running": True, "pids": [99], "rssMB": rss_mb}), \
                    patch.object(orch, "_quit_just_in", return_value={"ok": True}) as mock_quit:
                res = orch.just_in_guard_tick(now=100.0)
            if protected:
                self.assertEqual(res["action"], "none")
                mock_quit.assert_not_called()
            elif rss_mb >= 6144.0:
                self.assertEqual(res["action"], "quit")
                mock_quit.assert_called_once()
            else:
                self.assertEqual(res["action"], "none")

        # Explicit TOCTOU race: operator enters arming DURING /bin/ps!
        bridge = _MockBridgeForProps()
        orch = StudioOrchestrator(bridge, {"orchestrator": {"enabled": True, "justInGuardEnabled": False, "studioIdleAutoShutdownMinutes": 0}})

        def ps_with_concurrent_arm():
            orch._set_state("arming", "camera_power", "Operator pressed ARM mid-ps")
            return {"running": True, "pids": [99], "rssMB": 9999.0}

        with patch.object(orch, "_inspect_just_in_process", side_effect=ps_with_concurrent_arm), \
                patch.object(orch, "_quit_just_in") as mock_quit:
            res = orch.just_in_guard_tick(now=500.0)
        self.assertEqual(res["action"], "none")
        mock_quit.assert_not_called()

    # ------------------------------------------------------------------
    # B14 & I9: Power-cut fail-closed auto-confirm & 60-min idle shutdown
    # ------------------------------------------------------------------
    def test_b14_i9_fail_closed_auto_confirm_and_idle_shutdown_property(self):
        for usb_detected in (True, False, None):
            bridge = _MockBridgeForProps()
            bridge.rodecaster_usb_detected = usb_detected
            orch = StudioOrchestrator(
                bridge,
                {
                    "orchestrator": {
                        "enabled": True,
                        "autoConfirmRodecasterOnArm": True,
                        "autoConfirmRodecasterMinutes": 600,
                        "justInGuardEnabled": False,
                        "studioIdleAutoShutdownMinutes": 0,
                    }
                },
            )
            with patch.object(orch, "_ensure_just_in_ready", return_value=True):
                res = orch.arm(skip_cameras=True, synchronous=True)
            self.assertIs(res["ok"], usb_detected is True)
            self.assertFalse(res.get("rodecasterAutoConfirm", {}).get("ok"))
            self.assertEqual(bridge.confirm_calls, [])

        # TOCTOU: operator presses ARM while idle shutdown is probing Kasa (20s call)
        bridge = _MockBridgeForProps()
        orch = StudioOrchestrator(
            bridge,
            {
                "orchestrator": {
                    "enabled": True,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 60,
                    "studioIdleCheckIntervalSeconds": 300,
                }
            },
        )
        orch._plugs_on_idle_since = 0.0

        def kasa_probe_during_arm():
            orch._set_state("arming", "camera_power", "Operator pressed ARM")
            return {"checked": True, "anyOn": True, "onPlugs": ["camera-one"]}

        with patch.object(orch, "_check_kasa_any_on", side_effect=kasa_probe_during_arm), \
                patch.object(orch, "cams_off") as mock_off:
            res = orch.studio_idle_shutdown_tick(now=4000.0, force_check=True)
        self.assertEqual(res["action"], "none")
        mock_off.assert_not_called()

    # ------------------------------------------------------------------
    # B15: Offline or crashing OBS must NEVER block ARM, RECORD, or STOP
    # ------------------------------------------------------------------
    def test_b15_slow_successful_obs_and_ordered_stop(self):
        b = _MockBridgeForProps()
        o = StudioOrchestrator(b, {"orchestrator": {"obs": {"enabled": True}, "quitJustInAfterStopSeconds": 0}})
        entered, release = threading.Event(), threading.Event()
        actions = []
        def obs(action):
            actions.append(action)
            entered.set()
            release.wait(3)
            return {"ok": True}
        o._obs_try = obs
        o._send_midi_toggle = lambda: {"ok": True}
        try:
            with ThreadPoolExecutor(1) as pool:
                self.assertTrue(pool.submit(o.record, skip_cameras=True).result(timeout=1)["ok"])
                self.assertTrue(entered.wait(1))
                self.assertTrue(pool.submit(o.stop).result(timeout=1)["ok"])
                self.assertEqual(actions, ["StartRecord"])
        finally:
            release.set()
        o._obs_thread.join(2)
        self.assertEqual(actions, ["StartRecord", "StopRecord"])

    def test_b15_obs_offline_never_blocks_property(self):
        for exc in (ConnectionRefusedError("OBS closed"), TimeoutError("OBS hung"), RuntimeError("OBS auth failed")):
            bridge = _MockBridgeForProps()
            orch = StudioOrchestrator(
                bridge,
                {
                    "orchestrator": {
                        "enabled": True,
                        "quitJustInAfterStopSeconds": 0,
                        "justInGuardEnabled": False,
                        "studioIdleAutoShutdownMinutes": 0,
                        "obs": {"enabled": True},
                        "rodecasterMidi": {"enabled": True, "cc": 17},
                    }
                },
            )
            with patch.object(orch, "_ensure_just_in_ready", return_value=True), \
                    patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": True, "cc": 17}), \
                    patch("v4_bridge.obs_request", side_effect=exc):
                arm_res = orch.arm(skip_cameras=True, synchronous=True)
                self.assertTrue(arm_res["ok"])
                rec_res = orch.record(skip_cameras=True)
                self.assertTrue(rec_res["ok"])
                self.assertTrue(rec_res["obs"]["pending"])
                orch._obs_thread.join(1)
                self.assertFalse(orch._obs_result["ok"])
                stop_res = orch.stop()
                self.assertTrue(stop_res["ok"])
                orch._obs_thread.join(1)

    # ------------------------------------------------------------------
    # I9 / B14: /Volumes/<vol> mount-point verification across readiness,
    # retention, storage_manager, and ingest (never fooled by stale dir)
    # ------------------------------------------------------------------
    def test_i9_b14_volumes_mount_point_guard_property(self):
        from ingest import is_volume_mounted
        from retention import prune_verified_local_media
        from storage_manager import existing_storage_path
        from v4_bridge import Bridge

        # Temp dirs and local user dirs are always permitted (preserves unit tests & internal SSD).
        for local_path in (
            Path("/tmp/studioos_test"),
            Path("/var/folders/8k/tmp123/delivery"),
            Path("/Users/podcaststudio/Documents/OBS_MASTERS"),
        ):
            self.assertTrue(is_volume_mounted(local_path), f"Local path must pass: {local_path}")

        # Bare /Volumes root is never a valid mount point.
        self.assertFalse(is_volume_mounted(Path("/Volumes")))

        # Stale unmounted /Volumes/<name> paths MUST fail closed across all layers.
        stale_vol = Path("/Volumes/specialized2026/studio/Studio Recordings")
        with patch("ingest.os.path.ismount", return_value=False):
            self.assertFalse(is_volume_mounted(stale_vol))
            self.assertIsNone(existing_storage_path(stale_vol))

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src = root / "src"
                src.mkdir()
                old_clip = src / "old_take.mov"
                old_clip.write_bytes(b"precious 4k master")
                old_mtime = time.time() - (30 * 86400)
                os.utime(old_clip, (old_mtime, old_mtime))

                # Even if Path.is_dir() returns True for a stale /Volumes dir, retention MUST refuse!
                orig_is_dir = Path.is_dir

                def fake_is_dir(p: Path) -> bool:
                    if str(p).startswith("/Volumes/specialized2026"):
                        return True
                    return orig_is_dir(p)

                with patch.object(Path, "is_dir", fake_is_dir):
                    ret = prune_verified_local_media(src, stale_vol, retain_days=14.0, dry_run=False)
                self.assertFalse(ret["ok"])
                self.assertIn("not mounted", ret.get("error", "").lower())
                self.assertTrue(old_clip.exists(), "Local master must NEVER be pruned against unmounted /Volumes dir")

                # Bridge._post_readiness() must report deliveryVolume=False for stale unmounted /Volumes dir!
                bridge = Bridge.__new__(Bridge)
                bridge.source_root = src
                bridge.backup_root = None
                bridge.proxy_working_root = root / "proxies"
                bridge.delivery_root = stale_vol
                bridge.proxy_delivery_root = stale_vol / "Proxies"
                bridge.audio_delivery_root = stale_vol / "Audio"
                bridge.local_only = False
                bridge.ffmpeg_path = "/bin/sh"
                bridge.ffprobe_path = "/bin/sh"
                with patch.object(Path, "is_dir", fake_is_dir):
                    readiness = bridge._post_readiness()
                self.assertFalse(readiness["ok"])
                self.assertFalse(readiness["checks"]["deliveryVolume"])
                self.assertFalse(readiness["checks"]["proxyDeliveryVolume"])
                self.assertFalse(readiness["checks"]["audioDeliveryVolume"])

                # open_delivered_files() must also refuse stale unmounted /Volumes ghost directories!
                with patch.object(Path, "is_dir", fake_is_dir), \
                        patch("v4_bridge.subprocess.run") as mock_open:
                    with self.assertRaisesRegex(RuntimeError, "No verified delivery folders"):
                        bridge.open_delivered_files("masters")
                    mock_open.assert_not_called()

        # When genuinely mounted (ismount=True), /Volumes/<name> passes!
        with patch("ingest.os.path.ismount", return_value=True):
            self.assertTrue(is_volume_mounted(stale_vol))

    # ------------------------------------------------------------------
    # Legacy /v4/record/no-camera/* HTTP routes & .command shim compatibility
    # ------------------------------------------------------------------
    def test_legacy_no_camera_endpoints_and_command_shims_compatibility(self):
        import json
        import subprocess
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, Request, build_opener
        from v4_bridge import Bridge, Handler, StudioHTTPServer

        repo_root = Path(__file__).resolve().parents[2]
        stop_cmd = repo_root / "strict_studio_stop_v4_local.command"
        no_cam_cmd = repo_root / "record_no_camera_v4_local.command"

        bridge = Bridge.__new__(Bridge)
        bridge.config = {}
        bridge.recording = False
        bridge.post_status = {"state": "idle"}
        bridge.no_camera_action_lock = threading.Lock()
        bridge.no_camera_action = {"state": "idle"}
        bridge.mac_notifications = False
        bridge.obs_host = "127.0.0.1"
        bridge.obs_port = 4455
        bridge.obs_timeout = 1.0
        bridge.obs_password = None
        bridge.api = MagicMock()
        bridge.audio_backup = None
        stop_calls: list[dict] = []

        def fake_prepare():
            return {"ok": True, "rodecaster_usb_detected": True}

        def fake_start(_fn=""):
            bridge.recording = True
            return {"ok": True, "channels": ["Channel1"]}

        def fake_stop(*, defer_upload: bool = False):
            bridge.recording = False
            stop_calls.append({"defer_upload": defer_upload})
            res = {"ok": True, "channels": ["Channel1"]}
            if defer_upload:
                res["uploadDeferred"] = True
            return res

        bridge.discover = bridge.prepare = fake_prepare
        bridge._start_recording = fake_start
        bridge._stop_recording = fake_stop

        orch = StudioOrchestrator(
            bridge,
            {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "rodecasterMidi": {"enabled": True, "cc": 17},
                    "obs": {"enabled": False},
                    "zowie": {"enabled": False},
                    "kasa": {"cameraPlugs": []},
                }
            },
        )
        bridge.orchestrator = orch

        class _CompatHandler(Handler):
            def log_message(self, format, *args):
                return

        _CompatHandler.bridge = bridge
        server = StudioHTTPServer(("127.0.0.1", 0), _CompatHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        srv_thread.start()
        opener = build_opener(ProxyHandler({}))

        def post(path: str, payload: dict | None = None) -> tuple[int, dict]:
            raw = json.dumps(payload or {}).encode("utf-8")
            req = Request(
                f"http://127.0.0.1:{port}{path}",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with opener.open(req, timeout=5.0) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        midi_count = 0

        def fake_midi(**_kw):
            nonlocal midi_count
            midi_count += 1
            return {"ok": True, "cc": 17}

        try:
            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi), \
                    patch.object(orch, "_ensure_just_in_ready", return_value=True), \
                    patch.object(orch, "_quit_just_in", return_value={"ok": True}):
                # 1. Legacy /v4/record/no-camera/arm -> start -> stop succeeds seamlessly!
                code, arm_res = post("/v4/record/no-camera/arm", {"synchronous": True})
                self.assertEqual(code, 200)
                self.assertTrue(arm_res["ok"])

                code, start_res = post("/v4/record/no-camera/start")
                self.assertEqual(code, 200)
                self.assertTrue(start_res["ok"])
                self.assertTrue(start_res["skipCameras"])
                self.assertEqual(midi_count, 1)

                code, stop_res = post("/v4/record/no-camera/stop")
                self.assertEqual(code, 200)
                self.assertTrue(stop_res["ok"])
                self.assertEqual(midi_count, 2)
                self.assertEqual(stop_calls[-1], {"defer_upload": False})

                code, ack_res = post("/v4/record/no-camera/acknowledge")
                self.assertEqual(code, 200)
                self.assertTrue(ack_res["ok"])

                # 2. Real bash shims: record_no_camera + strict_studio_stop (--no-upload / --defer-upload / DEFER_UPLOAD)
                env = {**os.environ, "STUDIO_V4_URL": f"http://127.0.0.1:{port}"}
                for stop_args, extra_env, expected_defer in (
                    ([], {}, False),
                    (["--no-upload"], {}, True),
                    (["--defer-upload"], {}, True),
                    ([], {"DEFER_UPLOAD": "true"}, True),
                ):
                    r_start = subprocess.run([str(no_cam_cmd)], env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(r_start.returncode, 0, r_start.stderr)
                    r_stop = subprocess.run(
                        [str(stop_cmd), *stop_args],
                        env={**env, **extra_env},
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
                    payload = json.loads(r_stop.stdout)
                    self.assertTrue(payload["ok"])
                    self.assertEqual(stop_calls[-1], {"defer_upload": expected_defer})
                    self.assertEqual(bool(payload.get("uploadDeferred", False)), expected_defer)

                # 3. Unknown option on strict_studio_stop_v4_local.command MUST fail closed (exit 1)!
                r_bad = subprocess.run([str(stop_cmd), "--unknown-flag"], env=env, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(r_bad.returncode, 0)
                self.assertIn("UNKNOWN OPTION", r_bad.stderr)

                # 4. Non-object JSON body must return clean HTTP 409 (never unhandled 500).
                bad_req = Request(
                    f"http://127.0.0.1:{port}/studio/stop",
                    data=b"[]",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    opener.open(bad_req, timeout=5.0)
                self.assertEqual(ctx.exception.code, 409)

                # Disabled means no new admission, including legacy command settings.
                bridge.config["noCameraRecord"] = {"recordCommand": "/retired", "stopCommand": "/retired"}
                self.assertEqual(post("/v4/record/no-camera/start")[0], 200)
                orch.enabled = False
                for route in ("/v4/record/no-camera/arm", "/v4/record/no-camera/start", "/studio/record"):
                    code, blocked = post(route)
                    self.assertEqual(code, 409)
                    self.assertFalse(blocked["ok"])
                code, stopped = post("/v4/record/no-camera/stop")
                self.assertEqual(code, 200)
                self.assertTrue(stopped["ok"])
                orch.enabled = True
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
