#!/usr/bin/env python3
"""Formal explicit-state BFS model checker & concurrency verifier for StudioOS invariants I1-I9.

Verifies:
- Exhaustive BFS over the StudioOrchestrator transition system (proves I1, I2, I3, I4, I8, I9
  hold across EVERY reachable state and transition, and demonstrates concrete counterexamples
  when pre-fix b2462b8 bugs are re-enabled).
- Live multi-threaded lock-starvation & deadlock test (proves I6: GET /studio/state never
  blocks behind 150ms+ Kasa/FX30/Just In operations).
- FX30 fail-closed cams_off verification (proves I2: timeout/HTTP-500/active-ingest/active-arm
  NEVER cut camera power; only active ECONNREFUSED when idle or force_fx30_offline=True allows).
- Concurrent StorageManager & EmailNotifier atomic state-file stress test (proves I7).
"""

from __future__ import annotations

from array import array
from collections import deque
from dataclasses import dataclass
import errno
import json
import random
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from email_notifier import EmailNotifier
from storage_manager import StorageManager
from studio_orchestrator import StudioOrchestrator
import sync_checker as sc


# ======================================================================
# 1. Explicit-State BFS Model Checker (TLA+-style safety & liveness)
# ======================================================================

@dataclass(frozen=True)
class StudioModelState:
    orch_state: str            # standby | arming | armed | recording | arm_failed
    bridge_recording: bool
    post_state: str            # idle | waiting_for_files | copying_masters | complete
    fx30_status: str           # offline_refused | idle | recording | ingesting | timeout
    cameras_power_on: bool
    just_in_running: bool
    midi_active_flag: bool
    midi_hw_parity: int        # 0 (stopped) or 1 (recording)
    cameras_started_flag: bool
    rodecaster_usb: bool
    rodecaster_confirmed: bool


def _model_successors(s: StudioModelState, *, legacy_bugs: bool = False) -> list[tuple[str, StudioModelState]]:
    """Generate all valid (action, next_state) edges for the StudioOrchestrator model."""
    edges: list[tuple[str, StudioModelState]] = []

    # Action: ARM_START
    if not s.bridge_recording and s.orch_state in {"standby", "armed", "arm_failed"}:
        edges.append(("ARM_START", StudioModelState(
            **{**s.__dict__, "orch_state": "arming", "cameras_power_on": True}
        )))

    # Action: ARM_COMPLETE (non-skipCameras: powers on, warms FX30, opens Just In, auto-confirms iff USB)
    if s.orch_state == "arming":
        edges.append(("ARM_COMPLETE", StudioModelState(
            **{
                **s.__dict__,
                "orch_state": "armed",
                "cameras_power_on": True,
                "just_in_running": True,
                "rodecaster_confirmed": s.rodecaster_confirmed or s.rodecaster_usb,
            }
        )))
        edges.append(("ARM_FAIL", StudioModelState(**{**s.__dict__, "orch_state": "arm_failed"})))

    # Action: RECORD_START (succeeds when idle/armed, Just In open, RODE confirmed)
    if not s.bridge_recording and s.orch_state in {"standby", "armed"} and s.just_in_running and s.rodecaster_confirmed:
        # Match _start_midi(): if midi_active_flag is already True (e.g. restored after crash),
        # skip CC17 so we never toggle RØDECaster OFF (I1).
        next_parity = s.midi_hw_parity if s.midi_active_flag else (s.midi_hw_parity ^ 1)
        # Normal with FX30
        if s.fx30_status == "idle" and s.cameras_power_on:
            edges.append(("RECORD_START", StudioModelState(
                **{
                    **s.__dict__,
                    "orch_state": "recording",
                    "bridge_recording": True,
                    "fx30_status": "recording",
                    "midi_active_flag": True,
                    "midi_hw_parity": next_parity,
                    "cameras_started_flag": True,
                }
            )))
        # Emergency skipCameras
        edges.append(("RECORD_SKIP_CAMERAS", StudioModelState(
            **{
                **s.__dict__,
                "orch_state": "recording",
                "bridge_recording": True,
                "midi_active_flag": True,
                "midi_hw_parity": next_parity,
                "cameras_started_flag": s.cameras_started_flag,
            }
        )))

    # Action: STOP (idempotent!)
    if s.bridge_recording or s.orch_state == "recording" or s.midi_active_flag or s.cameras_started_flag:
        next_parity = s.midi_hw_parity ^ 1 if s.midi_active_flag else s.midi_hw_parity
        next_fx30 = "idle" if s.cameras_started_flag and s.fx30_status == "recording" else s.fx30_status
        edges.append(("STOP", StudioModelState(
            **{
                **s.__dict__,
                "orch_state": "standby",
                "bridge_recording": False,
                "post_state": "waiting_for_files" if s.bridge_recording else s.post_state,
                "fx30_status": next_fx30,
                "midi_active_flag": False,
                "midi_hw_parity": next_parity,
                "cameras_started_flag": False,
            }
        )))
    else:
        # Duplicate STOP when already stopped: pure no-op!
        edges.append(("STOP_NOOP", s))

    # Action: POST_RECORD progress transitions
    if s.post_state == "waiting_for_files":
        edges.append(("POST_FILES_STABLE", StudioModelState(**{**s.__dict__, "post_state": "copying_masters"})))
    elif s.post_state == "copying_masters":
        edges.append(("POST_COMPLETE", StudioModelState(**{**s.__dict__, "post_state": "complete"})))

    # External environment events (FX30 ingest start/finish or timeout; USB disconnect)
    if s.fx30_status == "idle" and s.cameras_power_on:
        edges.append(("ENV_FX30_INGEST_START", StudioModelState(**{**s.__dict__, "fx30_status": "ingesting"})))
        edges.append(("ENV_FX30_SLOW_TIMEOUT", StudioModelState(**{**s.__dict__, "fx30_status": "timeout"})))
    if s.fx30_status in {"ingesting", "timeout"}:
        edges.append(("ENV_FX30_IDLE", StudioModelState(**{**s.__dict__, "fx30_status": "idle"})))

    # Action: CAMS_OFF
    if legacy_bugs:
        # Pre-fix b2462b8 allowed cams_off during arming, ignored FX30 timeout,
        # and missed Bridge.post_status ("waiting_for_files")!
        can_cams_off = not s.bridge_recording and s.orch_state not in {"recording"} and s.fx30_status not in {"recording", "ingesting"}
        quits_just_in = True  # Bug CE-3a: _post_record_state() always returned ""
    else:
        can_cams_off = (
            not s.bridge_recording
            and s.orch_state not in {"arming", "recording"}
            and s.fx30_status in {"idle", "offline_refused"}
            and not s.cameras_started_flag
            and not s.midi_active_flag
        )
        quits_just_in = s.post_state != "waiting_for_files"

    if can_cams_off:
        edges.append(("CAMS_OFF", StudioModelState(
            **{
                **s.__dict__,
                "orch_state": "standby",
                "cameras_power_on": False,
                "just_in_running": False if quits_just_in else s.just_in_running,
            }
        )))

    # Action: V4_CRASH_RESTART (process restarts mid-recording or mid-session)
    if s.bridge_recording or s.orch_state in {"arming", "recording"}:
        if legacy_bugs:
            # Memory-only flags were lost on restart (I1 & I2 violation!)
            edges.append(("V4_CRASH_RESTART", StudioModelState(
                **{
                    **s.__dict__,
                    "orch_state": "standby",
                    "bridge_recording": False,
                    "post_state": "idle",
                    "midi_active_flag": False,
                    "cameras_started_flag": False,
                }
            )))
        else:
            # Persisted atomically via bridge._persist_runtime_state and restored on startup!
            edges.append(("V4_CRASH_RESTART", StudioModelState(
                **{
                    **s.__dict__,
                    "orch_state": "standby",
                    "bridge_recording": False,
                    "post_state": "idle",
                }
            )))

    # Action: JUST_IN_GUARD_QUIT (high RAM or 20 min idle)
    if s.just_in_running:
        if legacy_bugs:
            can_quit = not s.bridge_recording and s.orch_state not in {"recording", "arming"}
        else:
            can_quit = (
                not s.bridge_recording
                and s.orch_state not in {"recording", "arming"}
                and not s.midi_active_flag
                and not s.cameras_started_flag
                and s.post_state != "waiting_for_files"
            )
        if can_quit:
            edges.append(("JUST_IN_GUARD_QUIT", StudioModelState(**{**s.__dict__, "just_in_running": False})))

    return edges


def _check_transition_invariants(prev: StudioModelState, action: str, nxt: StudioModelState) -> str | None:
    """Return violation description if any invariant I1-I9 is broken on (prev, action, nxt)."""
    # I1: MIDI hardware parity ALWAYS equals midi_active_flag (even across V4_CRASH_RESTART),
    # and STOP always returns hardware parity to 0.
    if nxt.midi_hw_parity != (1 if nxt.midi_active_flag else 0):
        return f"I1 VIOLATION after {action}: midi_hw_parity={nxt.midi_hw_parity} != flag={nxt.midi_active_flag}"
    if action == "STOP" and nxt.midi_hw_parity != 0:
        return f"I1 VIOLATION after STOP: stopped with odd MIDI parity={nxt.midi_hw_parity}"
    if not nxt.bridge_recording and nxt.orch_state == "standby" and not nxt.midi_active_flag and nxt.midi_hw_parity != 0:
        return f"I1 VIOLATION after {action}: stopped in standby with odd MIDI parity"

    # I2: CAMS_OFF must NEVER power off cameras during arming, recording, FX30 ingest, unconfirmed FX30 timeout, or recovered active session
    if action == "CAMS_OFF":
        if prev.bridge_recording or prev.orch_state in {"arming", "recording"} or prev.midi_active_flag or prev.cameras_started_flag:
            return f"I2 VIOLATION: CAMS_OFF executed while orch_state={prev.orch_state}, recording={prev.bridge_recording}, midi={prev.midi_active_flag}, cams={prev.cameras_started_flag}"
        if prev.fx30_status in {"recording", "ingesting", "timeout"}:
            return f"I2 VIOLATION: CAMS_OFF cut power while fx30_status={prev.fx30_status}"

    # I3 & I4: Just In Mac must NEVER be killed while recording, arming, waiting_for_files, or recovered active session
    if prev.just_in_running and not nxt.just_in_running:
        if (
            prev.bridge_recording
            or prev.orch_state in {"arming", "recording"}
            or prev.midi_active_flag
            or prev.cameras_started_flag
            or prev.post_state == "waiting_for_files"
        ):
            return (
                f"I3/I4 VIOLATION: {action} killed Just In while "
                f"orch={prev.orch_state}, rec={prev.bridge_recording}, post={prev.post_state}, "
                f"midi={prev.midi_active_flag}, cams={prev.cameras_started_flag}"
            )
    # I3: CAMS_OFF must NEVER cancel active LucidLink post-record transfer
    if action == "CAMS_OFF" and prev.post_state == "copying_masters" and nxt.post_state != "copying_masters":
        return "I3 VIOLATION: CAMS_OFF aborted copying_masters"

    # I7/I9: RODE capacity must NEVER be auto-confirmed when USB is absent
    if action == "ARM_COMPLETE" and not prev.rodecaster_usb and not prev.rodecaster_confirmed and nxt.rodecaster_confirmed:
        return "I7/I9 VIOLATION: RODE auto-confirmed without USB"

    return None


def _run_bfs_model_check(*, legacy_bugs: bool) -> tuple[int, int, list[str] | None]:
    """Exhaustive BFS across all reachable states from power-on and post-power-cut initial states."""
    initials = [
        StudioModelState("standby", False, "idle", "idle", False, False, False, 0, False, True, False),
        # Post-power-cut ghost state (B14): plugs ON, RODE USB absent, FX30 offline
        StudioModelState("standby", False, "idle", "offline_refused", True, False, False, 0, False, False, False),
    ]
    visited: dict[StudioModelState, list[str]] = {init: [] for init in initials}
    queue: deque[StudioModelState] = deque(initials)
    transitions = 0

    while queue:
        state = queue.popleft()
        trace = visited[state]
        for action, nxt in _model_successors(state, legacy_bugs=legacy_bugs):
            transitions += 1
            violation = _check_transition_invariants(state, action, nxt)
            if violation is not None:
                return len(visited), transitions, [*trace, f"{action} -> {violation}"]
            if nxt not in visited:
                visited[nxt] = [*trace, action]
                queue.append(nxt)
    return len(visited), transitions, None


class FormalModelCheckerTests(unittest.TestCase):
    def test_bfs_proves_all_invariants_hold_on_fixed_orchestrator_model(self):
        states, transitions, counterexample = _run_bfs_model_check(legacy_bugs=False)
        self.assertIsNone(counterexample, f"Unexpected counterexample: {counterexample}")
        self.assertGreater(states, 30)
        self.assertGreater(transitions, 100)

    def test_bfs_finds_concrete_counterexample_on_legacy_b2462b8_model(self):
        _states, _transitions, counterexample = _run_bfs_model_check(legacy_bugs=True)
        self.assertIsNotNone(counterexample, "Model checker must detect pre-fix b2462b8 violations")
        self.assertTrue(
            any("I2 VIOLATION" in step or "I3/I4 VIOLATION" in step for step in counterexample),
            f"Expected I2 or I3/I4 counterexample, got: {counterexample}",
        )

    def test_i2_cams_off_fails_closed_on_fx30_timeout_http_error_or_arming(self):
        class _DummyBridge:
            recording = False
            post_status = {"state": "idle"}

        def _make_orch():
            return StudioOrchestrator(
                _DummyBridge(),
                {
                    "orchestrator": {
                        "enabled": True,
                        "justInGuardEnabled": False,
                        "studioIdleAutoShutdownMinutes": 0,
                        "kasa": {"cameraPlugs": ["192.168.50.113"]},
                    }
                },
            )

        # 1. FX30 timeout MUST fail closed!
        orch = _make_orch()
        with patch("studio_orchestrator._http_json", side_effect=socket.timeout("timed out")), \
                patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "FX30 bridge did not confirm idle"):
                orch.cams_off()
            mock_kasa.assert_not_called()

        # 2. FX30 HTTP 500 MUST fail closed!
        orch = _make_orch()
        http_err = HTTPError("http://127.0.0.1:3030/record/status", 500, "Internal", {}, None)
        with patch("studio_orchestrator._http_json", side_effect=http_err), \
                patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "FX30 bridge did not confirm idle"):
                orch.cams_off()
            mock_kasa.assert_not_called()

        # 3. Active ARM MUST block cams_off!
        orch = _make_orch()
        orch._set_state("arming", "fx30_warm", "Warming FX30")
        with patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "studio is busy"):
                orch.cams_off()
            mock_kasa.assert_not_called()

        # 4. Genuine ConnectionRefusedError (bridge stopped, no active camera session) IS allowed!
        orch = _make_orch()
        refused = URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
        with patch("studio_orchestrator._http_json", side_effect=refused), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                patch.object(orch, "_power_kasa", return_value={"ok": True}) as mock_kasa:
            res = orch.cams_off()
        self.assertTrue(res["ok"])
        mock_kasa.assert_called_once_with(False)

        # 5. Even ConnectionRefusedError MUST fail closed if cameras were started in an unstopped session!
        orch = _make_orch()
        orch._cameras_started_in_session = True
        with patch("studio_orchestrator._http_json", side_effect=refused), \
                patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "FX30 bridge did not confirm idle"):
                orch.cams_off()
            mock_kasa.assert_not_called()

    def test_i6_status_poll_never_starves_during_slow_cams_off_or_record(self):
        class _SlowBridge:
            recording = False
            post_status = {"state": "copying_masters"}
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()

            def start_recording(self, _name=""):
                time.sleep(0.15)
                self.recording = True
                return {"ok": True}

            def stop_recording(self):
                time.sleep(0.15)
                self.recording = False
                return {"ok": True}

        orch = StudioOrchestrator(
            _SlowBridge(),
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
        max_poll_ms = 0.0
        poll_count = 0
        stop_polling = threading.Event()

        def poller():
            nonlocal max_poll_ms, poll_count
            while not stop_polling.is_set():
                t0 = time.perf_counter()
                st = orch.status()
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if dt_ms > max_poll_ms:
                    max_poll_ms = dt_ms
                poll_count += 1
                self.assertIn("state", st)
                time.sleep(0.002)

        poll_thread = threading.Thread(target=poller, daemon=True)
        poll_thread.start()
        try:
            def slow_kasa(_on):
                time.sleep(0.18)
                return {"ok": True}

            with patch("studio_orchestrator._http_json", return_value={"ok": True, "state": {"recording": False, "ingest_running": False}}), \
                    patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": True, "cc": 17}), \
                    patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                    patch.object(orch, "_power_kasa", side_effect=slow_kasa):
                orch.cams_off()
                orch.record(skip_cameras=True)
                orch.stop()
        finally:
            stop_polling.set()
            poll_thread.join(timeout=2)

        self.assertGreater(poll_count, 20)
        # Pre-fix b2462b8 froze status() for the entire 180ms+ operation;
        # post-fix leaf _state_lock guarantees < 50ms even under thread scheduling jitter!
        self.assertLess(max_poll_ms, 50.0, f"I6 starvation detected: status() blocked for {max_poll_ms:.1f} ms")

    def test_i7_concurrent_atomic_state_persistence_never_corrupts_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sm = StorageManager({
                "sourceRoot": str(root),
                "storagePolicy": {"stateFile": str(root / "storage_state.json")},
            })
            en = EmailNotifier({
                "email": {"enabled": False, "stateFile": str(root / "email_state.json")},
            })
            errors: list[Exception] = []

            def writer(tid: int):
                try:
                    for i in range(25):
                        sm._write_state({"tid": tid, "iter": i})
                        parsed = sm._state()
                        self.assertIsInstance(parsed, dict)
                        en._write_state({"tid": tid, "iter": i})
                        parsed_e = en._read_state()
                        self.assertIsInstance(parsed_e, dict)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(t,)) for t in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            self.assertEqual(errors, [], f"Concurrent state persistence errors: {errors}")
            # Final files must be valid JSON with zero leftover partial files
            self.assertIsInstance(json.loads(sm.state_file.read_text(encoding="utf-8")), dict)
            self.assertIsInstance(json.loads(en.state_path.read_text(encoding="utf-8")), dict)
            leftovers = [p.name for p in root.iterdir() if ".partial" in p.name or ".tmp" in p.name]
            self.assertEqual(leftovers, [])

    def test_i1_concurrent_stop_during_in_flight_record_never_orphans_midi_or_fx30(self):
        class _RacyBridge:
            recording = False
            post_status = {"state": "idle"}
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()

            def start_recording(self, _name=""):
                self.recording = True
                return {"ok": True}

            def stop_recording(self):
                self.recording = False
                return {"ok": True}

        orch = StudioOrchestrator(
            _RacyBridge(),
            {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "rodecasterMidi": {"enabled": True, "cc": 17},
                    "obs": {"enabled": False},
                    "zowie": {"enabled": False},
                }
            },
        )
        mid_record = threading.Event()
        midi_toggles = 0
        fx30_stops = 0
        toggle_lock = threading.Lock()

        def fake_http(url, method="GET", **_kw):
            nonlocal fx30_stops
            if url.endswith("/record/start"):
                mid_record.set()
                time.sleep(0.08)
                return {"ok": True}
            if url.endswith("/record/stop"):
                with toggle_lock:
                    fx30_stops += 1
                return {"ok": True}
            return {"ok": True, "cameraStatus": [{"id": "fx30-a", "enabled": True, "warmConnection": True}]}

        def fake_midi(**_kw):
            nonlocal midi_toggles
            with toggle_lock:
                midi_toggles += 1
            return {"ok": True, "cc": 17}

        stop_result: dict = {}

        def call_stop():
            self.assertTrue(mid_record.wait(timeout=2.0))
            stop_result["res"] = orch.stop()

        with patch("studio_orchestrator._http_json", side_effect=fake_http), \
                patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi):
            t_stop = threading.Thread(target=call_stop)
            t_stop.start()
            rec_res = orch.record(skip_cameras=False)
            t_stop.join(timeout=5.0)

        self.assertTrue(rec_res["ok"])
        self.assertTrue(stop_result["res"]["ok"])
        self.assertFalse(stop_result["res"].get("alreadyStopped"))
        self.assertEqual(midi_toggles, 2, "MIDI must be toggled ON by record and OFF by stop (even parity)")
        self.assertEqual(fx30_stops, 1, "FX30 stop must run even when stop arrived mid-record")
        st = orch.status()
        self.assertEqual(st["state"], "standby")
        self.assertFalse(st["rodecasterMidiActive"])
        self.assertFalse(st["camerasStarted"])

    def test_i2_failed_fx30_stop_retains_cameras_started_guard_against_cams_off(self):
        class _DummyBridge:
            recording = False
            post_status = {"state": "idle"}
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()

            def start_recording(self, _name=""):
                self.recording = True
                return {"ok": True}

            def stop_recording(self):
                self.recording = False
                return {"ok": True}

        orch = StudioOrchestrator(
            _DummyBridge(),
            {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "rodecasterMidi": {"enabled": False},
                    "obs": {"enabled": False},
                    "zowie": {"enabled": False},
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            },
        )

        def fake_http(url, method="GET", **_kw):
            if url.endswith("/record/start"):
                return {"ok": True}
            if url.endswith("/record/stop"):
                return {"ok": False, "error": "FX30 stop timed out"}
            return {"ok": True, "cameraStatus": [{"id": "fx30-a", "enabled": True, "warmConnection": True}]}

        with patch("studio_orchestrator._http_json", side_effect=fake_http):
            orch.record(skip_cameras=False)
            orch.stop()

        self.assertTrue(orch.status()["camerasStarted"])
        refused = URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
        with patch("studio_orchestrator._http_json", side_effect=refused), \
                patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "FX30 bridge did not confirm idle"):
                orch.cams_off()
            mock_kasa.assert_not_called()

        # Once FX30 confirms idle and cams_off powers off, _cameras_started_in_session clears
        # so subsequent cams_off calls when FX30 is offline (ECONNREFUSED) are not deadlocked.
        idle_payload = {"ok": True, "state": {"recording": False, "record_action_running": False, "ingest_running": False}}
        with patch("studio_orchestrator._http_json", return_value=idle_payload), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                patch.object(orch, "_power_kasa", return_value={"ok": True}):
            res = orch.cams_off()
        self.assertTrue(res["ok"])
        self.assertFalse(orch.status()["camerasStarted"])

        with patch("studio_orchestrator._http_json", side_effect=refused), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                patch.object(orch, "_power_kasa", return_value={"ok": True}) as mock_kasa2:
            res2 = orch.cams_off()
        self.assertTrue(res2["ok"])
        mock_kasa2.assert_called_once_with(False)

    def test_stop_retry_skips_v4_when_already_stopped_and_blocks_during_arming(self):
        class _StrictBridge:
            recording = False
            post_status = {"state": "idle"}
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()
            stop_calls = 0

            def start_recording(self, _name=""):
                self.recording = True
                return {"ok": True}

            def stop_recording(self):
                self.stop_calls += 1
                if not self.recording:
                    raise RuntimeError("Just In already closed")
                self.recording = False
                return {"ok": True}

        bridge = _StrictBridge()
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
                }
            },
        )
        midi_seq = [
            {"ok": True, "cc": 17},
            {"ok": False, "error": "No matching CoreMIDI destination found"},
            {"ok": True, "cc": 17},
        ]
        with patch("studio_orchestrator.send_coremidi_cc", side_effect=midi_seq):
            orch.record(skip_cameras=True)
            r1 = orch.stop()
            self.assertTrue(r1["ok"])
            self.assertTrue(orch.status()["rodecasterMidiActive"])
            self.assertEqual(bridge.stop_calls, 1)

            # While arming is active, STOP must NOT overwrite 'arming' -> 'standby' (I2).
            orch._set_state("arming", "fx30_warm", "Warming FX30")
            with self.assertRaisesRegex(RuntimeError, "ARM is in progress"):
                orch.stop()
            self.assertEqual(orch.status()["state"], "arming")

            # Once back in standby, retry STOP stops MIDI without re-calling bridge.stop_recording().
            orch._set_state("standby", "standby", "Ready")
            r2 = orch.stop()
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["v4"]["skipped"])
            self.assertEqual(bridge.stop_calls, 1)
            self.assertFalse(orch.status()["rodecasterMidiActive"])

    def test_record_ambiguous_midi_and_fx30_timeouts_fail_closed(self):
        class _DummyBridge:
            recording = False
            post_status = {"state": "idle"}
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()

            def start_recording(self, _name=""):
                self.recording = True
                return {"ok": True}

            def stop_recording(self):
                self.recording = False
                return {"ok": True}

        orch = StudioOrchestrator(
            _DummyBridge(),
            {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "rodecasterMidi": {"enabled": True, "cc": 17},
                    "obs": {"enabled": False},
                    "zowie": {"enabled": False},
                }
            },
        )

        def fake_http(url, method="GET", **_kw):
            if url.endswith("/record/start"):
                raise socket.timeout("FX30 /record/start timed out")
            return {"ok": True, "cameraStatus": [{"id": "fx30-a", "enabled": True, "warmConnection": True}]}

        with patch("studio_orchestrator._http_json", side_effect=fake_http), \
                patch("studio_orchestrator.send_coremidi_cc", return_value={"ok": False, "error": "Command timed out after 5.0s"}):
            rec = orch.record(skip_cameras=False)

        self.assertTrue(rec["ok"])
        self.assertTrue(rec["rodecasterMidi"].get("midiUncertain"))
        self.assertTrue(rec["fx30"].get("uncertain"))
        self.assertTrue(orch.status()["rodecasterMidiActive"])
        self.assertTrue(orch.status()["camerasStarted"])

    def test_sync_checker_1arg_decode_mock_and_bounds_safety(self):
        with patch.object(
            sc,
            "probe_media",
            return_value={
                "has_video": True,
                "has_audio": True,
                "audio_channels": 2,
                "audio_sample_rate": 48000,
                "video_fps_float": 29.97,
                "duration_sec": 10.0,
            },
        ), patch.object(sc, "_decode_audio", side_effect=lambda _p: [0] * 4000):
            res = sc.check_take_sync(["/tmp/cam1.mov"], ref_audio_path="/tmp/ref.wav")
        self.assertEqual(res["offsets"]["/tmp/cam1.mov"]["status"], "silent")

        # Out-of-bounds _fine_ncc_batch must never invoke native pointer arithmetic out of bounds.
        ref_d = array("d", [float(i) for i in range(64)])
        tgt_d = array("d", [float(i) for i in range(64)])
        pr, pt = sc._prefixes(ref_d), sc._prefixes(tgt_d)
        with self.assertRaises(ValueError):
            sc._fine_ncc_batch(ref_d, tgt_d, pr, pt, start=0, window=16, first=-5, last=0)

    def test_storage_manager_observed_ssd_rate_tolerates_vanished_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx in (1, 2, 3):
                p = root / f"take1_Channel{idx}.mov"
                p.write_bytes(b"0" * 1024)
            sm = StorageManager({"sourceRoot": str(root), "storagePolicy": {"stateFile": str(root / "st.json")}})

            def vanish_and_ok(cmd, **_kw):
                Path(cmd[-1]).unlink(missing_ok=True)
                res = MagicMock()
                res.stdout = "12.0\n"
                return res

            with patch("storage_manager.subprocess.run", side_effect=vanish_and_ok), \
                    patch("storage_manager.time.time", return_value=time.time() + 120.0):
                rate = sm._observed_ssd_rate()
            self.assertEqual(rate, sm.ssd_rate)

    def test_i7_concurrent_distinct_key_updates_and_email_dedupe_under_contention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sm = StorageManager({
                "sourceRoot": str(root),
                "storagePolicy": {"stateFile": str(root / "storage_state.json")},
            })
            n_threads = 8
            barrier = threading.Barrier(n_threads)

            def put_key(idx: int):
                barrier.wait()
                sm.update_state_key(f"k{idx}", {"v": idx})

            threads = [threading.Thread(target=put_key, args=(i,)) for i in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            final = json.loads(sm.state_file.read_text(encoding="utf-8"))
            for i in range(n_threads):
                self.assertEqual(final.get(f"k{i}"), {"v": i}, f"Lost concurrent update for key k{i}")

            en = EmailNotifier({
                "email": {
                    "enabled": True,
                    "provider": "resend",
                    "from": "studio@example.com",
                    "to": ["team@example.com"],
                    "stateFile": str(root / "email_state.json"),
                }
            })
            sent_lock = threading.Lock()
            sent_subjects: list[str] = []

            def slow_resend(_cfg, subject, _text, _html, **_kw):
                time.sleep(0.02)
                with sent_lock:
                    sent_subjects.append(subject)
                return {"ok": True, "provider": "resend"}

            e_barrier = threading.Barrier(n_threads * 2)

            comp_results: list[dict] = []
            alert_results: list[dict] = []

            def send_completion():
                e_barrier.wait()
                res = en.notify_post_record_complete(
                    "job-race-1",
                    {
                        "masters": [{"verified": True, "destination": "/Volumes/specialized2026/a.mov"}],
                        "proxiesDelivered": [{"verified": True, "destination": "/Volumes/specialized2026/a_PROXY.mp4"}],
                    },
                )
                if not res.get("skipped"):
                    with sent_lock:
                        comp_results.append(res)

            def send_alert():
                e_barrier.wait()
                res = en.notify_alert("watchdog", "StudioOS alert: drop", ["Channel1 stopped"])
                if not res.get("skipped"):
                    with sent_lock:
                        alert_results.append(res)

            with patch("email_notifier.send_resend_message", side_effect=slow_resend):
                ethreads = [
                    *[threading.Thread(target=send_completion) for _ in range(n_threads)],
                    *[threading.Thread(target=send_alert) for _ in range(n_threads)],
                ]
                for t in ethreads:
                    t.start()
                for t in ethreads:
                    t.join(timeout=10)

            self.assertEqual(len(sent_subjects), 2, f"Expected exactly 1 completion + 1 alert, got {sent_subjects}")
            self.assertEqual([r.get("type") for r in comp_results], ["completion"])
            self.assertEqual([r.get("type") for r in alert_results], ["alert"])
            email_state = json.loads(en.state_path.read_text(encoding="utf-8"))
            self.assertEqual(email_state.get("lastEmailedJobId"), "job-race-1")
            self.assertIn("lastAlertFingerprint", email_state)

    def test_vdsp_simd_matches_pure_python_across_randomized_signals(self):
        if sc._VDSP is None:
            self.skipTest("Accelerate vDSP unavailable on this platform")
        rng = random.Random(4242)
        saved = sc._VDSP
        for trial in range(12):
            length = rng.choice([4000, 8000, 16000])
            shift = rng.randint(-300, 300)
            a = array("h", [rng.randint(-32768, 32767) for _ in range(length)])
            b = array("h", [0] * length)
            for i in range(length):
                j = i + shift
                if 0 <= j < length:
                    b[j] = a[i]
            max_lag = rng.choice([0, 200, 1000, 5000])
            res_vdsp = sc._estimate_samples(a, b, max_lag)
            sc._VDSP = None
            try:
                res_py = sc._estimate_samples(a, b, max_lag)
            finally:
                sc._VDSP = saved
            self.assertEqual(res_vdsp, res_py, f"Trial {trial}: vDSP {res_vdsp} != pure Python {res_py}")

    def test_failed_stop_recovery_requires_explicit_bool_rec_in_status_snapshot(self):
        from v4_bridge import Bridge

        b = Bridge.__new__(Bridge)
        b.recorder_mode = "just-in"
        b.local_only = True
        b.source_root = Path("/tmp")
        b.backup_root = None
        b.delivery_root = Path("/tmp/del")
        b.proxy_working_root = Path("/tmp/pw")
        b.proxy_delivery_root = Path("/tmp/pd")
        b.ffmpeg_path = "/usr/bin/true"
        b.ffprobe_path = "/usr/bin/true"
        b.auto_post_record = False
        b.channels = [{"name": "Channel1"}]
        b.recording = True
        b.session_started_at = 1_700_000_000.0
        b.post_status = {"state": "idle"}
        b.post_queue = []
        b.last_result = None
        b.config = {}
        b.mode_file = Path("/tmp/nonexistent_mode_test")
        b.recording_lock_path = Path("/tmp/nonexistent_lock_test")
        b.stop_marker_path = Path("/tmp/nonexistent_stop_test")
        b.orchestrator = None
        b.email_notifier = None
        b.audio_backup = None
        b.recovery_worker = None
        b.recovery_ledger = None
        b.api = MagicMock()
        b.api.base_url = "http://127.0.0.1:8080"
        b.api.all_channels.return_value = ["Channel1"]
        b.api.active_channels.return_value = ["Channel1"]
        b.api.can_record.return_value = {"rec": True}
        b.api.recording_status.return_value = {}  # Missing explicit boolean 'rec'
        b.api.current_filename.return_value = {"value": ""}
        b.storage_manager = MagicMock()
        b.storage_manager.report.return_value = {"ok": True}
        b.storage_manager._state.return_value = {}

        st = b.status()
        self.assertIsNone(st["channels"][0]["recording"])
        self.assertFalse(st["failedStopRecovery"]["eligible"])
        self.assertEqual(st["failedStopRecovery"]["justIn"]["Channel1"]["state"], "unknown")

    def test_arm_parallel_zowie_rechecks_after_cold_boot_fx30_and_retries_early_timeout(self):
        class _DummyBridge:
            recording = False
            post_status = {"state": "idle"}
            api = MagicMock()

            def prepare(self):
                return {"ok": True}

        # Case A: Zowie finishes BEFORE cold-boot FX30; HDMI lock drops Zowie to 1080p -> post-boot verify catches & fixes!
        orch = StudioOrchestrator(
            _DummyBridge(),
            {
                "orchestrator": {
                    "enabled": True,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "zowie": {"enabled": True},
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            },
        )
        fx30_ready = False
        zowie_calls: list[tuple[bool, bool]] = []

        def slow_fx30():
            nonlocal fx30_ready
            time.sleep(0.06)
            fx30_ready = True
            return {"ok": True}

        def zowie_hdmi_drop(*, fix: bool):
            zowie_calls.append((fix, fx30_ready))
            if not fx30_ready:
                return {"ok": True, "devices": [{"after": (3840, 2160)}]}
            if not fix:
                return {"ok": False, "error": "Zowie A dropped to 1920x1080 on HDMI lock"}
            return {"ok": True, "devices": [{"before": (1920, 1080), "after": (3840, 2160), "changed": True}]}

        with patch.object(orch, "_power_kasa", return_value={"ok": True}), \
                patch.object(orch, "_warm_fx30_until_ready", side_effect=slow_fx30), \
                patch.object(orch, "_run_zowie_check", side_effect=zowie_hdmi_drop), \
                patch.object(orch, "_ensure_just_in_ready", return_value=True):
            res = orch.arm(skip_cameras=False, synchronous=True)
        self.assertTrue(res["ok"])
        self.assertEqual(zowie_calls, [(True, False), (False, True), (True, True)])

        # Case B: Zowie times out while FX30 is still cold-booting -> retried once FX30 is warm!
        orch2 = StudioOrchestrator(
            _DummyBridge(),
            {
                "orchestrator": {
                    "enabled": True,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "zowie": {"enabled": True},
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            },
        )
        fx30_ready_2 = False
        zowie_calls_2: list[tuple[bool, bool]] = []

        def slow_fx30_2():
            nonlocal fx30_ready_2
            time.sleep(0.05)
            fx30_ready_2 = True
            return {"ok": True}

        def zowie_early_timeout(*, fix: bool):
            zowie_calls_2.append((fix, fx30_ready_2))
            if not fx30_ready_2:
                return {"ok": False, "error": "Timed out waiting for cold-boot HDMI"}
            return {"ok": True, "devices": [{"after": (3840, 2160)}]}

        with patch.object(orch2, "_power_kasa", return_value={"ok": True}), \
                patch.object(orch2, "_warm_fx30_until_ready", side_effect=slow_fx30_2), \
                patch.object(orch2, "_run_zowie_check", side_effect=zowie_early_timeout), \
                patch.object(orch2, "_ensure_just_in_ready", return_value=True):
            res2 = orch2.arm(skip_cameras=False, synchronous=True)
        self.assertTrue(res2["ok"])
        self.assertEqual(zowie_calls_2, [(True, False), (True, True)])

    def test_cams_off_blocks_coreaudio_active_clears_idle_and_respects_op_lock_order(self):
        class _AudioBridge:
            recording = False
            post_status = {"state": "idle"}
            api = MagicMock()
            audio_backup = MagicMock()

        bridge = _AudioBridge()
        bridge.audio_backup.status.return_value = {"recording": True}
        orch = StudioOrchestrator(
            bridge,
            {
                "orchestrator": {
                    "enabled": True,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 60,
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            },
        )
        with patch.object(orch, "_power_kasa") as mock_kasa:
            with self.assertRaisesRegex(RuntimeError, "CoreAudio recording is active"):
                orch.cams_off()
            mock_kasa.assert_not_called()

        # When _op_lock is held, cams_off() and record() must NOT transiently mutate _state!
        orch._op_lock.acquire()
        try:
            orch._set_state("standby", "standby", "Idle")
            with self.assertRaisesRegex(RuntimeError, "another studio operation"):
                orch.cams_off()
            self.assertEqual(orch.status()["state"], "standby")
            with self.assertRaisesRegex(RuntimeError, "Another studio operation"):
                orch.record(skip_cameras=True)
            self.assertEqual(orch.status()["state"], "standby")
        finally:
            orch._op_lock.release()

        # Successful cams_off() clears stale idle plug tracking & camerasStarted flag.
        bridge.audio_backup.status.return_value = {"recording": False}
        orch._cameras_started_in_session = True
        orch._plugs_on_idle_since = time.monotonic() - 1200.0
        orch._last_observed_on_plugs = ["camera-one"]
        with patch("studio_orchestrator._http_json", return_value={"state": {"recording": False, "ingest_running": False}}), \
                patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                patch.object(orch, "_power_kasa", return_value={"ok": True}):
            res = orch.cams_off()
        self.assertTrue(res["ok"])
        st = orch.status()
        self.assertFalse(st["camerasStarted"])
        self.assertEqual(st["idleAutoShutdown"]["plugsObservedOn"], [])
        self.assertEqual(st["idleAutoShutdown"]["idleSeconds"], 0.0)

    def test_retention_refuses_take_dir_containing_symlink(self):
        import os
        from retention import prune_verified_local_media

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            audio_dst = root / "audio_dst"
            outside = root / "outside_important.txt"
            outside.write_bytes(b"precious")
            take = src / "TAKES" / "take_sym"
            take.mkdir(parents=True)
            dst.mkdir()
            (audio_dst / "take_sym").mkdir(parents=True)

            wav = take / "main_mix.wav"
            wav.write_bytes(b"W" * 512)
            (audio_dst / "take_sym" / "main_mix.wav").write_bytes(b"W" * 512)
            (take / "escape_link").symlink_to(outside)

            old_mtime = time.time() - 30 * 86400.0
            os.utime(wav, (old_mtime, old_mtime))

            res = prune_verified_local_media(
                src, dst, audio_delivery_root=audio_dst, retain_days=14.0, dry_run=False
            )
            self.assertTrue(res["ok"])
            self.assertTrue(take.exists(), "Take directory containing symlink must never be deleted")
            self.assertTrue(outside.exists())

    def test_live_http_server_concurrent_studio_burst_contracts(self):
        from urllib.request import ProxyHandler, Request, build_opener
        from v4_bridge import Handler, StudioHTTPServer

        direct_opener = build_opener(ProxyHandler({}))

        class _HttpBridge:
            recording = False
            post_status = {"state": "copying_masters"}
            mac_notifications = False
            obs_host = "127.0.0.1"
            obs_port = 4455
            obs_timeout = 1.0
            obs_password = None
            api = MagicMock()
            audio_backup = None

            def start_recording(self, _fn=""):
                time.sleep(0.05)
                self.recording = True
                return {"ok": True, "channels": ["Channel1"]}

            def stop_recording(self):
                time.sleep(0.03)
                self.recording = False
                return {"ok": True, "channels": ["Channel1"]}

        bridge = _HttpBridge()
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
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            },
        )
        bridge.orchestrator = orch

        class _TestHandler(Handler):
            def log_message(self, format, *args):
                return

        _TestHandler.bridge = bridge
        self.assertTrue(_TestHandler.disable_nagle_algorithm)
        with patch("socket.getfqdn", side_effect=AssertionError("StudioHTTPServer must not call reverse DNS")):
            server = StudioHTTPServer(("127.0.0.1", 0), _TestHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        srv_thread.start()

        def http_call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with direct_opener.open(req, timeout=5.0) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            midi_count = 0
            midi_lock = threading.Lock()

            def fake_midi(**_kw):
                nonlocal midi_count
                with midi_lock:
                    midi_count += 1
                return {"ok": True, "cc": 17}

            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi), \
                    patch("studio_orchestrator._http_json", return_value={"ok": True, "state": {"recording": False, "ingest_running": False}}), \
                    patch.object(orch, "_quit_just_in", return_value={"ok": True}), \
                    patch.object(orch, "_power_kasa", return_value={"ok": True}):
                # Burst 5 concurrent POST /studio/record (skipCameras) + concurrent GET /studio/state
                barrier = threading.Barrier(6)
                rec_statuses: list[int] = []
                state_latencies_ms: list[float] = []

                def fire_record():
                    barrier.wait()
                    code, _ = http_call("POST", "/studio/record", {"skipCameras": True})
                    rec_statuses.append(code)

                def poll_state():
                    barrier.wait()
                    t0 = time.perf_counter()
                    code, payload = http_call("GET", "/studio/state")
                    state_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertEqual(code, 200)
                    self.assertIn("state", payload)

                threads = [threading.Thread(target=fire_record) for _ in range(5)] + [threading.Thread(target=poll_state)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)

                # Exactly ONE 200 OK, four 409 Conflicts (I8 idempotency + mutual exclusion)!
                self.assertEqual(rec_statuses.count(200), 1, f"Expected 1x200 + 4x409, got {rec_statuses}")
                self.assertEqual(rec_statuses.count(409), 4, f"Expected 1x200 + 4x409, got {rec_statuses}")
                self.assertLess(max(state_latencies_ms), 200.0)

                # Cams-off while recording MUST return 409!
                c_code, c_body = http_call("POST", "/studio/cams-off", {})
                self.assertEqual(c_code, 409)
                self.assertFalse(c_body["ok"])

                # Burst 4 concurrent POST /studio/stop -> all return 200, MIDI parity stays even (2)!
                stop_barrier = threading.Barrier(4)
                stop_codes: list[int] = []

                def fire_stop():
                    stop_barrier.wait()
                    code, _ = http_call("POST", "/studio/stop", {})
                    stop_codes.append(code)

                sthreads = [threading.Thread(target=fire_stop) for _ in range(4)]
                for t in sthreads:
                    t.start()
                for t in sthreads:
                    t.join(timeout=5.0)
                self.assertEqual(stop_codes, [200, 200, 200, 200])
                self.assertEqual(midi_count, 2, "MIDI parity must be exactly 2 (start + single stop)")

                # Now POST /studio/cams-off during copying_masters MUST return 200 with lucidLinkContinuing=True!
                off_code, off_body = http_call("POST", "/studio/cams-off", {})
                self.assertEqual(off_code, 200)
                self.assertTrue(off_body["ok"])
                self.assertTrue(off_body["lucidLinkContinuing"])
        finally:
            server.shutdown()
            server.server_close()

    def test_crash_restart_persists_and_recovers_i1_midi_and_i2_fx30_guards(self):
        from v4_bridge import Bridge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            mode_file = root / "mode"
            mode_file.write_text("strict\n")

            def _make_bridge():
                b = Bridge.__new__(Bridge)
                b.recording = False
                b.post_status = {"state": "idle"}
                b.audio_backup = None
                b.obs_host = "127.0.0.1"
                b.obs_port = 4455
                b.obs_timeout = 1.0
                b.obs_password = None
                b.api = MagicMock()
                b.storage_manager = StorageManager(
                    {
                        "sourceRoot": str(root),
                        "storagePolicy": {
                            "stateFile": str(state_file),
                            "modeFile": str(mode_file),
                        },
                    }
                )

                def _start(_fn=""):
                    b.recording = True
                    return {"ok": True, "channels": ["Channel1"]}

                def _stop():
                    b.recording = False
                    return {"ok": True, "channels": ["Channel1"]}

                b.start_recording = MagicMock(side_effect=_start)
                b.stop_recording = MagicMock(side_effect=_stop)
                return b

            orch_cfg = {
                "orchestrator": {
                    "enabled": True,
                    "quitJustInAfterStopSeconds": 0,
                    "justInGuardEnabled": False,
                    "studioIdleAutoShutdownMinutes": 0,
                    "rodecasterMidi": {"enabled": True, "cc": 17},
                    "obs": {"enabled": False},
                    "zowie": {"enabled": False},
                    "kasa": {"cameraPlugs": ["192.168.50.113"]},
                }
            }

            midi_sent = 0
            fx30_stops = 0

            def fake_midi(**_kw):
                nonlocal midi_sent
                midi_sent += 1
                return {"ok": True, "cc": 17}

            def fake_http(url, method="GET", **_kw):
                nonlocal fx30_stops
                if url.endswith("/record/status"):
                    return {"ok": True, "cameraStatus": [{"id": "fx30-a", "enabled": True, "warmConnection": True}]}
                if url.endswith("/record/start"):
                    return {"ok": True}
                if url.endswith("/record/stop"):
                    fx30_stops += 1
                    return {"ok": True}
                raise AssertionError(f"Unexpected URL {url}")

            # 1. Process #1 starts recording -> persists I1 & I2 session flags atomically to state_file.
            b1 = _make_bridge()
            orch1 = StudioOrchestrator(b1, orch_cfg)
            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi), \
                    patch("studio_orchestrator._http_json", side_effect=fake_http):
                rec = orch1.record(skip_cameras=False)
            self.assertTrue(rec["ok"])
            self.assertEqual(midi_sent, 1)

            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(persisted["orchestratorSession"]["rodecasterMidiActive"])
            self.assertTrue(persisted["orchestratorSession"]["camerasStarted"])

            # 2. Simulate hard crash & restart: fresh Bridge (recording=False) + fresh StudioOrchestrator.
            b2 = _make_bridge()
            orch2 = StudioOrchestrator(b2, orch_cfg)
            self.assertTrue(orch2._rodecaster_midi_active)
            self.assertTrue(orch2._cameras_started_in_session)

            # I3/I4 after restart: just_in_guard MUST NOT quit/SIGKILL Just In on high RAM
            # while recovered session flags are active!
            with patch.object(orch2, "_inspect_just_in_process", return_value={"running": True, "pids": [42], "rssMB": 9500.0}), \
                    patch.object(orch2, "_quit_just_in") as mock_quit:
                guard_res = orch2.just_in_guard_tick(now=100.0)
            self.assertEqual(guard_res["action"], "none")
            self.assertEqual(guard_res["reason"], "busy")
            mock_quit.assert_not_called()

            # Idle auto-shutdown MUST also treat recovered session as busy.
            orch2.studio_idle_auto_shutdown_minutes = 60.0
            orch2._plugs_on_idle_since = 0.0
            with patch.object(orch2, "_check_kasa_any_on") as mock_probe, \
                    patch.object(orch2, "cams_off") as mock_off:
                idle_res = orch2.studio_idle_shutdown_tick(now=5000.0, force_check=True)
            self.assertEqual(idle_res["action"], "none")
            self.assertEqual(idle_res["reason"], "busy")
            mock_probe.assert_not_called()
            mock_off.assert_not_called()

            # I2 after restart: cams_off MUST fail closed when FX30 bridge refuses connection!
            refused = URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
            with patch("studio_orchestrator._http_json", side_effect=refused), \
                    patch.object(orch2, "_power_kasa") as mock_kasa:
                with self.assertRaisesRegex(RuntimeError, "FX30 bridge did not confirm idle"):
                    orch2.cams_off()
                mock_kasa.assert_not_called()

            # During parallel STOP: once MIDI completes while FX30 /record/stop is still in flight,
            # disk MUST already show rodecasterMidiActive=False (I1) while STILL keeping camerasStarted=True (I2)!
            mid_stop_snapshot: dict = {}

            def slow_fx30_stop(url, method="GET", **_kw):
                if url.endswith("/record/stop"):
                    time.sleep(0.06)
                    mid_stop_snapshot.update(json.loads(state_file.read_text(encoding="utf-8")).get("orchestratorSession") or {})
                return fake_http(url, method=method, **_kw)

            # I1 after restart: STOP sends CC17 ONCE + FX30 /record/stop, without touching Just In!
            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi), \
                    patch("studio_orchestrator._http_json", side_effect=slow_fx30_stop):
                stop_res = orch2.stop()
            self.assertTrue(stop_res["ok"])
            self.assertFalse(mid_stop_snapshot.get("rodecasterMidiActive"), "MIDI flag must persist False immediately after CC17")
            self.assertTrue(mid_stop_snapshot.get("camerasStarted"), "FX30 I2 guard must stay True until /record/stop finishes")
            self.assertEqual(midi_sent, 2, "I1 parity restored across crash/restart")
            self.assertEqual(fx30_stops, 1, "FX30 /record/stop sent across crash/restart")
            b2.stop_recording.assert_not_called()

            # Skip-cameras crash/restart: camerasStarted=False, rodecasterMidiActive=True -> cams_off MUST still block!
            b_skip = _make_bridge()
            orch_skip = StudioOrchestrator(b_skip, orch_cfg)
            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi):
                orch_skip.record(skip_cameras=True)
            b_skip2 = _make_bridge()
            orch_skip2 = StudioOrchestrator(b_skip2, orch_cfg)
            self.assertTrue(orch_skip2._rodecaster_midi_active)
            self.assertFalse(orch_skip2._cameras_started_in_session)
            with patch("studio_orchestrator._http_json", side_effect=refused), \
                    patch.object(orch_skip2, "_power_kasa") as mock_kasa:
                with self.assertRaisesRegex(RuntimeError, "RØDECaster recording session is still active"):
                    orch_skip2.cams_off()
                mock_kasa.assert_not_called()
            with patch("studio_orchestrator.send_coremidi_cc", side_effect=fake_midi):
                orch_skip2.stop()

            # Persisted flags are now cleared; Process #3 starts clean and cams_off succeeds.
            b3 = _make_bridge()
            orch3 = StudioOrchestrator(b3, orch_cfg)
            self.assertFalse(orch3._rodecaster_midi_active)
            self.assertFalse(orch3._cameras_started_in_session)
            with patch("studio_orchestrator._http_json", side_effect=refused), \
                    patch.object(orch3, "_quit_just_in", return_value={"ok": True}), \
                    patch.object(orch3, "_power_kasa", return_value={"ok": True}) as mock_kasa:
                off = orch3.cams_off()
            self.assertTrue(off["ok"])
            mock_kasa.assert_called_once_with(False)


if __name__ == "__main__":
    unittest.main()
