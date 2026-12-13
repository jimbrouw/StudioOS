#!/usr/bin/env python3
"""Unified StudioOS V5 Orchestrator embedded directly inside V4 Service.

Eliminates the 6-hop Companion -> bash -> V4 -> Companion hidden button -> bash
ping-pong loop by owning ARM, RECORD, STOP, and CAMS-OFF in one lock-protected
state machine with:
- Native TP-Link Kasa LAN smart-plug control (parallel, verified)
- Native CoreMIDI CC17 trigger for RØDECaster Pro II microSD (toggle-safe)
- Direct FX30 bridge (:3030) warm/start/stop coordination
- Always-optional, non-blocking OBS support
- Built-in skipCameras ("Record Without FX30s") emergency fallback
- Cancellable post-stop Just In Mac auto-quit (prevents Just In RAM leak)
"""

from __future__ import annotations

import json
import math
import uuid
from contextlib import contextmanager
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import errno
import os
import signal
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

_DIRECT_HTTP_OPENER = build_opener(ProxyHandler({}))

from kasa_control import get_plug_info, set_plugs


def parse_duplicate_subnet_routes(netstat_output: str, subnet_prefix: str = "192.168.50") -> list[str]:
    """Return sorted distinct interfaces that both claim routes on subnet_prefix (B7 guard)."""
    interfaces: set[str] = set()
    prefix = subnet_prefix.rstrip(".") + "."
    for raw_line in (netstat_output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("Routing", "Internet", "Destination")):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        dest, gateway, _flags, netif = parts[0], parts[1], parts[2], parts[3]
        if dest.startswith(prefix) or dest == subnet_prefix or dest.startswith(f"{subnet_prefix}/"):
            if gateway.startswith("link#"):
                interfaces.add(netif)
    return sorted(interfaces) if len(interfaces) > 1 else []


def detect_duplicate_subnet_routes(subnet_prefix: str = "192.168.50", *, timeout: float = 2.0) -> list[str]:
    """Inspect macOS routing table for conflicting interfaces on subnet_prefix."""
    try:
        completed = subprocess.run(
            ["/usr/sbin/netstat", "-rn", "-f", "inet"],
            capture_output=True,
            text=True,
            timeout=float(timeout),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    return parse_duplicate_subnet_routes(completed.stdout or "", subnet_prefix=subnet_prefix)


def _is_connection_refused(exc: BaseException) -> bool:
    """Return True only when a connection was actively refused (service genuinely offline)."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        if isinstance(current, OSError) and getattr(current, "errno", None) == errno.ECONNREFUSED:
            return True
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            current = reason
            continue
        current = current.__cause__ or current.__context__
    return False


def _midi_definitely_not_sent(midi_result: dict) -> bool:
    """Return True when coremidi_send failed strictly before invoking MIDISend."""
    return midi_result.get("sent") is False and midi_result.get("ok") is False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def resolve_coremidi_helper(explicit_path: str | None = None) -> str | None:
    """Locate the compiled coremidi_send helper (bundled in PyInstaller or local)."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path).expanduser())
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "coremidi_send")
        candidates.append(Path(sys.executable).resolve().parent / "coremidi_send")
    here = Path(__file__).resolve().parent
    candidates.append(here / "coremidi_send")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("coremidi_send")
    return found


def send_coremidi_cc(
    *,
    match: str = "RODECaster",
    channel: int = 1,
    cc: int = 17,
    value: int = 127,
    helper_path: str | None = None,
    timeout_seconds: float = 5.0,
) -> dict:
    """Invoke the native coremidi_send binary to send one MIDI CC message."""
    binary = resolve_coremidi_helper(helper_path)
    if not binary:
        return {"ok": False, "sent": False, "error": "coremidi_send helper binary is unavailable"}
    try:
        completed = subprocess.run(
            [
                binary,
                "--match", str(match),
                "--channel", str(int(channel)),
                "--cc", str(int(cc)),
                "--value", str(int(value)),
            ],
            capture_output=True,
            text=True,
            timeout=float(timeout_seconds),
            check=False,
        )
    except OSError as exc:
        return {"ok": False, "sent": False, "error": str(exc)}
    except subprocess.SubprocessError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        parsed = json.loads(completed.stdout)
        if not isinstance(parsed, dict):
            raise ValueError()
    except ValueError:
        return {"ok": False, "error": "Invalid CoreMIDI response"}
    if completed.returncode or parsed.get("sent") is not True:
        parsed["ok"] = False
    return parsed


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None, timeout: float = 10.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with _DIRECT_HTTP_OPENER.open(req, timeout=float(timeout)) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Invalid service response")
    return value


class StudioOrchestrator:
    """Unified studio ARM / RECORD / STOP / CAMS-OFF state machine."""

    def __init__(self, bridge, config: dict | None = None):
        self.bridge = bridge
        self.config = config or {}
        orch = self.config.get("orchestrator") or {}
        self.enabled = bool(orch.get("enabled", False))
        self.fx30_base_url = str(orch.get("fx30BaseUrl") or "http://127.0.0.1:3030").rstrip("/")
        self.fx30_arm_launcher = str(
            orch.get("fx30ArmLauncher") or "/Users/podcaststudio/Developer/StudioOS-Build-V4/arm_fx30_studio.sh"
        )
        self.just_in_app = str(orch.get("justInApp") or "/Applications/Just In Mac Lite NDI.app")
        self.obs_app = str(orch.get("obsApp") or "/Applications/OBS.app")
        self.launch_obs_on_arm = bool(orch.get("launchObsOnArm", False))
        self.quit_just_in_after_stop_seconds = float(orch.get("quitJustInAfterStopSeconds", 30.0))
        self.arm_wait_seconds = float(orch.get("armWaitSeconds", 120.0))

        kasa_cfg = orch.get("kasa") or {}
        self.kasa_camera_plugs = list(kasa_cfg.get("cameraPlugs") or [])
        self.kasa_port = int(kasa_cfg.get("port", 9999))
        self.kasa_timeout = float(kasa_cfg.get("timeoutSeconds", 4.0))
        self.kasa_command = kasa_cfg.get("command")
        self.kasa_arm_groups = list(kasa_cfg.get("armGroups") or ["cameras"])
        self.kasa_off_groups = list(kasa_cfg.get("offGroups") or ["cameras"])
        self.kasa_optional_groups = set(kasa_cfg.get("optionalGroups") or ["lights"])

        self.auto_confirm_rodecaster_on_arm = bool(orch.get("autoConfirmRodecasterOnArm", False))
        self.auto_confirm_rodecaster_minutes = float(orch.get("autoConfirmRodecasterMinutes", 600.0))

        self.just_in_guard_enabled = bool(orch.get("justInGuardEnabled", True))
        self.just_in_max_idle_memory_mb = float(orch.get("justInMaxIdleMemoryMB", 6144.0))
        self.just_in_max_idle_minutes = float(orch.get("justInMaxIdleMinutes", 20.0))
        self.just_in_guard_interval_seconds = max(5.0, float(orch.get("justInGuardIntervalSeconds", 30.0)))

        self.studio_idle_auto_shutdown_minutes = float(orch.get("studioIdleAutoShutdownMinutes", 60.0))
        self.studio_idle_check_interval_seconds = max(30.0, float(orch.get("studioIdleCheckIntervalSeconds", 300.0)))

        midi_cfg = orch.get("rodecasterMidi") or {}
        self.midi_enabled = bool(midi_cfg.get("enabled", True))
        self.midi_match = str(midi_cfg.get("match") or "RODECaster")
        self.midi_channel = int(midi_cfg.get("channel", 1))
        self.midi_cc = int(midi_cfg.get("cc", 17))
        self.midi_value = int(midi_cfg.get("value", 127))
        self.midi_helper_path = midi_cfg.get("helperPath")

        obs_cfg = orch.get("obs") or {}
        self.obs_control_enabled = bool(obs_cfg.get("enabled", False))

        zowie_cfg = orch.get("zowie") or {}
        self.zowie_enabled = bool(zowie_cfg.get("enabled", False))
        self.zowie_config_path = str(
            zowie_cfg.get("configPath") or "/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge/config.json"
        )

        # Lock hierarchy (I6 deadlock & starvation freedom):
        #   _op_lock (outer, serializes record/stop/cams_off)
        #     -> bridge.lock (when calling bridge.start_recording/stop_recording)
        #       -> _state_lock (inner leaf lock, microsecond in-memory updates ONLY)
        # status() ONLY acquires _state_lock so HTTP polling NEVER blocks on I/O.
        self._state_lock = threading.RLock()
        self._client_lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._lock = self._state_lock
        self._midi_helper_cached: str | None = resolve_coremidi_helper(self.midi_helper_path)
        self._arm_generation = 0
        self._state = "standby"
        self._phase = "standby"
        self._detail = "Ready — press ARM to power cameras and prepare Just In."
        self._last_error: str | None = None
        self._updated_at = _utc_now()
        self._skip_cameras_active = False
        self._cameras_started_in_session = False
        self._rodecaster_midi_active = False
        self._obs_started_in_session = False
        self._last_receipt: dict | None = None
        self._arm_thread: threading.Thread | None = None
        self._quit_cancel = threading.Event()
        self._quit_thread: threading.Thread | None = None
        self._guard_stop = threading.Event()
        self._guard_thread: threading.Thread | None = None
        self._just_in_idle_since: float | None = None
        self._just_in_last_rss_mb: float | None = None
        self._just_in_last_auto_quit_at: str | None = None
        self._just_in_last_auto_quit_reason: str | None = None
        self._plugs_on_idle_since: float | None = None
        self._last_idle_plug_check_mono: float | None = None
        self._last_observed_on_plugs: list[str] = []
        self._last_auto_shutdown_at: str | None = None
        self._last_auto_shutdown_reason: str | None = None
        self._restore_session_flags()
        if (self.enabled or hasattr(self.bridge, "capacity_session_id")) and (self.just_in_guard_enabled or self.studio_idle_auto_shutdown_minutes > 0):
            self._start_just_in_guard()

    def _restore_session_flags(self):
        self._journal_lock = threading.RLock()
        self._write_error = None
        self._revision = 0
        self._take_id = None
        self._midi = {"state": "idle", "confirmed": None}
        self._camera_states = {}
        self._camera_take = None
        self._commands = {}
        self._partial = False
        self._maintenance = None
        sm = getattr(self.bridge, "storage_manager", None)
        if not callable(getattr(sm, "_state", None)):
            return
        try:
            sess = sm._state().get("orchestratorSession", {})
            self._revision = int(sess.get("revision", 0))
            self._take_id = sess.get("takeId")
            self._commands = sess.get("commands", {})
            self._maintenance = sess.get("maintenance")
            self._partial = bool(sess.get("partial"))
            self._rodecaster_midi_active = bool(sess.get("rodecasterMidiActive"))
            self._cameras_started_in_session = bool(sess.get("camerasStarted"))
            self._obs_started_in_session = bool(sess.get("obsStarted"))
            self._camera_states = sess.get("cameras", {})
            self._camera_take = sess.get("cameraTake") or self._take_id
            self._camera_command = sess.get("cameraCommand")
            self._skip_cameras_active = bool(sess.get("skipCameras"))
            self._midi = dict(sess.get("midi", self._midi))
            if self._rodecaster_midi_active or self._midi.get("state") != "idle":
                self._midi["state"] = "unknown"
                self._detail = "Check physical RØDECaster REC light and timer, then reconcile."
            if self._cameras_started_in_session:
                self._camera_states = {k: "unknown" for k in self._camera_states}
        except Exception as exc:
            self._write_error = f"Unreadable control journal: {exc}"
            self._midi["state"] = "unknown"
            self._cameras_started_in_session = True

    def _persist_session_flags(self):
        """Serialize snapshots, including worker completions. Never write under _state_lock."""
        sm = getattr(self.bridge, "storage_manager", None)
        persist = getattr(sm, "update_state_key", None) or getattr(self.bridge, "_persist_runtime_state", None)
        with self._journal_lock:
            if self._write_error:
                raise RuntimeError(self._write_error)
            with self._state_lock:
                self._revision += 1
                payload = dict(revision=self._revision, takeId=self._take_id, midi=dict(self._midi),
                               cameraCommand=getattr(self, "_camera_command", None), cameraTake=self._camera_take,
                               cameras=dict(self._camera_states), commands=dict(self._commands),
                               partial=self._partial, maintenance=self._maintenance,
                               rodecasterMidiActive=self._rodecaster_midi_active,
                               camerasStarted=self._cameras_started_in_session,
                               obsStarted=self._obs_started_in_session, skipCameras=self._skip_cameras_active,
                               updatedAt=_utc_now())
            try:
                if callable(persist):
                    persist("orchestratorSession", payload)
            except Exception as exc:
                self._write_error = f"Critical state write failed. Check hardware: {exc}"
                self._midi = {**self._midi, "state": "unknown"}
                raise RuntimeError(self._write_error) from exc

    def reconcile_midi(self, recording, source, take_id):
        if type(recording) is not bool or not isinstance(source, str) or not source.strip():
            raise ValueError("Confirm physical REC and timer, with operator identity")
        with self._op_lock:
            if take_id != self._take_id or self._midi["state"] != "unknown":
                raise RuntimeError("Stale or unnecessary reconciliation")
            self._midi = {**self._midi, "state": "recording" if recording else "idle",
                          "confirmed": {"recording": recording, "by": source, "at": _utc_now()}}
            self._rodecaster_midi_active = recording
            self._persist_session_flags()
            return {"ok": True, "midi": self._midi}

    def _midi_dispatch(self, action):
        if self._midi["state"] == "unknown" or self._write_error:
            return {"ok": False, "midiUncertain": True, "error": "Check physical REC and timer"}
        prior = self._rodecaster_midi_active
        if action == "stop" and not prior:
            return {"ok": True, "skipped": True}
        if action == "start" and prior:
            return {"ok": False, "error": "Reconcile previous session"}
        self._midi = dict(state="starting" if action == "start" else "stopping",
                          confirmed=self._midi.get("confirmed"), action=action, operationId=uuid.uuid4().hex,
                          takeId=self._take_id, dispatch="pending", at=_utc_now())
        try:
            self._persist_session_flags()
            try:
                res = self._send_midi_toggle()
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            if res.get("ok") is True and not res.get("skipped"):
                active, outcome = action == "start", "accepted"
            elif _midi_definitely_not_sent(res) or res.get("skipped"):
                active, outcome = prior, "not_sent"
                res = {**res, "ok": False}
            else:
                active, outcome = prior, "unknown"
                res = {**res, "ok": False, "midiUncertain": True}
            with self._state_lock:
                self._rodecaster_midi_active = active
                state = "unknown" if outcome == "unknown" else ("recording" if active else "idle")
                self._midi = {**self._midi, "state": state, "dispatch": outcome, "physicalVerified": False}
            self._persist_session_flags()
            return {**res, "dispatch": outcome, "physicalVerified": False}
        except RuntimeError as exc:
            return {"ok": False, "midiUncertain": True, "error": str(exc)}

    def _fx_transition(self, action):
        command = uuid.uuid4().hex
        if action == "start" or not self._camera_take:
            self._camera_take = self._take_id
        payload = {"takeId": self._camera_take, "commandId": command}
        self._cameras_started_in_session = True
        self._camera_states = {k: "starting" if action == "start" else "stopping"
                               for k in (getattr(self, "_expected_camera_ids", None) if action == "start" else None)
                               or self._camera_states or ("fx30-a", "fx30-b", "fx30-c")}
        self._camera_command = command
        try:
            self._persist_session_flags()
            response = _http_json(f"{self.fx30_base_url}/record/{action}", method="POST", payload=payload, timeout=5)
            if response.get("ok") is not True or response.get("commandId") != command or not response.get("started"):
                raise RuntimeError("FX30 action not admitted")
            deadline = time.monotonic() + 25
            while True:
                data = _http_json(self.fx30_base_url + "/record/operation", timeout=2)
                if (data.get("commandId") != command or data.get("takeId") != self._camera_take
                        or data.get("record_action") != action):
                    raise RuntimeError("Unrelated FX30 outcome")
                if data.get("record_action_running") is False:
                    break
                if data.get("record_action_running") is not True or time.monotonic() >= deadline:
                    raise RuntimeError("FX30 outcome unknown")
                time.sleep(.1)
            cameras = data.get("cameras") or {}
            expected = "recording" if action == "start" else "idle"
            ok = (data.get("commandOk") is True and len(cameras) == 3
                  and set(cameras.values()) == {expected}
                  and (not hasattr(self.bridge, "config") or set(cameras) == set(self._camera_states)))
            if not ok and set(cameras) != set(self._camera_states):
                cameras = dict.fromkeys(self._camera_states, "unknown")
            self._camera_states = dict(cameras)
            self._cameras_started_in_session = action == "start" or not ok
            result = {**payload, "ok": ok, "cameras": cameras}
        except Exception as exc:
            self._camera_states = dict.fromkeys(self._camera_states, "unknown")
            result = {**payload, "ok": False, "uncertain": True, "error": str(exc)}
        if not self._write_error:
            self._persist_session_flags()
        return result

    def _optional_obs(self, action):
        if not self.obs_control_enabled:
            return {"ok": True, "skipped": True}
        previous = getattr(self, "_obs_thread", None)
        def worker():
            if previous:
                previous.join()
            self._obs_result = self._obs_try(action)
        self._obs_thread = threading.Thread(target=worker, name="optional-obs", daemon=True)
        self._obs_thread.start()
        return {"ok": True, "pending": True}

    @contextmanager
    def exclusive(self):
        if not self._op_lock.acquire(blocking=False):
            raise RuntimeError("Another studio operation is in progress")
        try:
            if self._maintenance or self._state == "arming":
                raise RuntimeError("Studio maintenance or ARM in progress")
            yield
        finally:
            self._op_lock.release()

    def begin_maintenance(self):
        """Reserve both controllers. No automatic expiry while a swap may be in progress."""
        with self.exclusive():
            b = self.bridge
            cleanup = getattr(b, "storage_cleanup_lock", None)
            audio = getattr(b, "audio_backup", None)
            if (self._state != "standby" or self._is_studio_busy_locked() or self._partial
                    or self._obs_started_in_session or self._midi.get("state") != "idle"
                    or self._post_record_state() not in {"idle", "complete"}
                    or getattr(b, "recovery_restart_attention", None)
                    or any(j.get("state") not in {"complete", "start_failed"} or not j.get("closed")
                           for j in getattr(b, "delivery_jobs", {}).values())
                    or (cleanup and cleanup.locked()) or not audio
                    or audio.status().get("recording") is not False or not self._writers_idle()):
                raise RuntimeError("Maintenance requires confirmed idle and resolved jobs")
            result = _http_json(self.fx30_base_url + "/record/power/reserve", method="POST", timeout=18)
            cameras = result.get("cameras", {})
            if (result.get("ok") is not True or not result.get("token")
                    or len(cameras) != 3 or set(cameras.values()) != {"idle"}):
                raise RuntimeError("No confirmed FX30 maintenance reservation")
            self._maintenance = dict(token=uuid.uuid4().hex, fx=result["token"], at=_utc_now())
            self._persist_session_flags()
            return {"ok": True, "token": self._maintenance["token"]}

    def maintenance_operation(self, token, action):
        with self._op_lock:
            if not self._maintenance or self._maintenance["token"] != token:
                raise RuntimeError("Invalid maintenance token")
            result = _http_json(self.fx30_base_url + "/record/power/" + action, method="POST",
                                payload={"token": self._maintenance["fx"]}, timeout=3)
            if result.get("ok") is not True:
                raise RuntimeError("Check FX30 reservation and physical state")
            if action == "release":
                self._maintenance = None
                self._persist_session_flags()
            return {"ok": True}

    def end_maintenance(self, token):
        return self.maintenance_operation(token, "release")

    def direct(self, start, **kwargs):
        """Direct V4 controls only the local channels, never another route's hardware."""
        with self.exclusive():
            if self._state in {"starting", "recording", "stopping", "shutting_down"}:
                raise RuntimeError("Studio session owns these channels. Use Studio STOP.")
            if start:
                if self._write_error or self._midi["state"] == "unknown" or self._rodecaster_midi_active or self.bridge.recording:
                    raise RuntimeError("Recorder reconciliation required")
                self._take_id = uuid.uuid4().hex
                self._persist_session_flags()
                result = self.bridge._start_recording(**kwargs)
            else:
                result = self.bridge._stop_recording(**kwargs)
            return {**result, "takeId": self._take_id}

    def command(self, path, body, perform):
        """Serialize client requests. Durably claim each supplied id before effects."""
        for key in ("skipCameras", "synchronous", "deferUpload", "dryRun"):
            if key in body and type(body[key]) is not bool:
                raise ValueError(f"{key} must be a JSON boolean")
        stop_take = self._take_id
        if not self._client_lock.acquire(blocking=path.endswith("/stop")):
            raise RuntimeError("Another studio command is in progress")
        try:
            cid = body.get("commandId", uuid.uuid4().hex)
            if not isinstance(cid, str) or not cid.strip() or len(cid) > 128:
                raise ValueError("Invalid command ID")
            request = json.dumps([path, body], sort_keys=True)
            if cid in self._commands:
                old = self._commands[cid]
                if old["request"] != request:
                    raise RuntimeError("Command ID has different arguments")
                return old["result"]
            if self._maintenance and path not in {"/studio/maintenance/end", "/studio/maintenance/validate"}:
                raise RuntimeError("Maintenance in progress")
            if path.endswith("/stop") and body.get("takeId", stop_take) != self._take_id:
                raise RuntimeError("Stale STOP for another take")
            if self._state == "arming" and not path.endswith("/arm"):
                raise RuntimeError("ARM is in progress")
            if not self.enabled and (path.startswith("/studio/") or "/no-camera/" in path):
                if not path.endswith(("/stop", "/reconcile")) and "/maintenance/" not in path:
                    raise RuntimeError("Studio orchestrator disabled")
            pending = {"ok": False, "commandId": cid, "error": "Interrupted command. Reconcile hardware."}
            self._commands[cid] = {"request": request, "result": pending}
            if not self._write_error or not path.endswith("/stop"):
                self._persist_session_flags()
            try:
                if path.startswith("/studio/") or path.startswith("/v4/record/") and not path.endswith("recover-failed-stop"):
                    result = perform()
                else:
                    with self.exclusive():
                        result = perform()
            except Exception as exc:
                self._commands[cid]["result"] = {**pending, "error": str(exc)}
                raise
            result = {**result, "commandId": cid, "takeId": self._take_id}
            # Do not embed historical receipts recursively in the journal.
            self._commands[cid]["result"] = {k: v for k, v in result.items() if k != "lastReceipt"}
            if not self._write_error:
                self._persist_session_flags()
            return result
        finally:
            self._client_lock.release()

    def _set_state(self, state: str, phase: str, detail: str, *, error: str | None = None) -> None:
        with self._state_lock:
            self._state = state
            self._phase = phase
            self._detail = detail
            self._last_error = error
            self._updated_at = _utc_now()

    def _is_just_in_protected_locked(self) -> bool:
        """True whenever Just In Mac must NOT be quit or SIGKILLed (I3 & I4)."""
        if bool(getattr(self.bridge, "recording", False)):
            return True
        if self._state in {"arming", "starting", "recording", "stopping"}:
            return True
        if self._state != "shutting_down" and (self._rodecaster_midi_active or self._cameras_started_in_session):
            return True
        if self._write_error or self._maintenance or self._midi["state"] == "unknown":
            return True
        if getattr(self.bridge, "writer_protected", False) or self._post_record_state() in {"queued", "waiting_for_files", "stop_unknown"}:
            return True
        return False

    def _is_just_in_protected(self) -> bool:
        with self._state_lock:
            return self._is_just_in_protected_locked()

    def _is_studio_busy_locked(self) -> bool:
        """True whenever hardware power cut or idle shutdown must be blocked (I2)."""
        return bool(
            getattr(self.bridge, "recording", False)
            or self._state in {"arming", "starting", "recording", "stopping", "shutting_down"}
            or self._is_just_in_protected_locked()
            or self._rodecaster_midi_active
            or self._cameras_started_in_session
        )

    def status(self) -> dict:
        with self._state_lock:
            return {
                "enabled": self.enabled, "takeId": self._take_id,
                "sampledAt": time.time(), "stale": False, "source": "local-control-state",
                "writerProtected": bool(getattr(self.bridge, "writer_protected", False)),
                "midi": dict(self._midi), "cameras": dict(self._camera_states), "cameraTake": self._camera_take,
                "reconciliationRequired": self._midi["state"] == "unknown",
                "criticalError": self._write_error, "partialRecording": self._partial,
                "maintenance": bool(self._maintenance), "revision": self._revision,
                "state": self._state,
                "phase": self._phase,
                "detail": self._detail,
                "error": self._last_error,
                "updatedAt": self._updated_at,
                "skipCameras": self._skip_cameras_active,
                "rodecasterMidiActive": self._rodecaster_midi_active,
                "camerasStarted": self._cameras_started_in_session,
                "midiHelperAvailable": self._midi_helper_cached is not None,
                "kasaPlugCount": len(self.kasa_camera_plugs),
                "justInGuard": {
                    "enabled": self.just_in_guard_enabled,
                    "maxIdleMemoryMB": self.just_in_max_idle_memory_mb,
                    "maxIdleMinutes": self.just_in_max_idle_minutes,
                    "lastRssMB": self._just_in_last_rss_mb,
                    "idleSeconds": (
                        round(max(0.0, time.monotonic() - self._just_in_idle_since), 1)
                        if self._just_in_idle_since is not None
                        else 0.0
                    ),
                    "lastAutoQuitAt": self._just_in_last_auto_quit_at,
                    "lastAutoQuitReason": self._just_in_last_auto_quit_reason,
                },
                "idleAutoShutdown": {
                    "enabled": self.studio_idle_auto_shutdown_minutes > 0,
                    "timeoutMinutes": self.studio_idle_auto_shutdown_minutes,
                    "checkIntervalSeconds": self.studio_idle_check_interval_seconds,
                    "plugsObservedOn": list(self._last_observed_on_plugs),
                    "idleSeconds": (
                        round(max(0.0, time.monotonic() - self._plugs_on_idle_since), 1)
                        if self._plugs_on_idle_since is not None
                        else 0.0
                    ),
                    "lastAutoShutdownAt": self._last_auto_shutdown_at,
                    "lastAutoShutdownReason": self._last_auto_shutdown_reason,
                },
                "lastReceipt": dict(self._last_receipt) if isinstance(self._last_receipt, dict) else None,
            }

    def _cancel_delayed_quit(self) -> None:
        with self._state_lock:
            self._quit_cancel.set()

    def _start_just_in_guard(self) -> None:
        if self._guard_thread and self._guard_thread.is_alive():
            return

        def _loop() -> None:
            while not self._guard_stop.is_set():
                if self._maintenance:
                    self._guard_stop.wait(1)
                    continue
                if self.just_in_guard_enabled:
                    try:
                        self.just_in_guard_tick()
                    except Exception as exc:
                        self._last_error = str(exc)
                if self.studio_idle_auto_shutdown_minutes > 0:
                    try:
                        self.studio_idle_shutdown_tick()
                    except Exception as exc:
                        self._last_error = str(exc)

                self._guard_stop.wait(min(30, self.just_in_guard_interval_seconds))

        self._guard_thread = threading.Thread(target=_loop, name="studio-justin-guard", daemon=True)
        self._guard_thread.start()

    def _check_kasa_any_on(self) -> dict:
        """Read-only check whether any configured camera or light plug is currently ON."""
        on_plugs: list[str] = []
        if self.kasa_command:
            groups = list(self.kasa_off_groups) or ["cameras"]

            def _status_group(group_name: str) -> tuple[str, list[str], bool]:
                try:
                    completed = subprocess.run(
                        [str(self.kasa_command), "status", str(group_name)],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    return str(group_name), [], False
                found: list[str] = []
                for line in (completed.stdout or "").splitlines():
                    stripped = line.strip()
                    if ": ON" in stripped.upper():
                        plug_name = stripped.split(":", 1)[0].strip() or str(group_name)
                        found.append(plug_name)
                lines = [l.strip().upper() for l in completed.stdout.splitlines() if l.strip()]
                valid = completed.returncode == 0 and bool(lines) and all(l.endswith((": ON", ": OFF")) for l in lines)
                if group_name == "cameras":
                    valid = valid and len(set(lines)) == 3
                return str(group_name), found, valid

            checked_any = True
            if len(groups) == 1:
                _, found, ok = _status_group(str(groups[0]))
                checked_any = ok
                on_plugs.extend(found)
            else:
                with ThreadPoolExecutor(max_workers=len(groups)) as pool:
                    for _, found, ok in pool.map(_status_group, [str(x) for x in groups]):
                        checked_any = checked_any and ok
                        on_plugs.extend(found)
            return {"checked": checked_any, "anyOn": bool(on_plugs), "onPlugs": on_plugs}

        if self.kasa_camera_plugs:
            def _probe_host(host: str) -> tuple[bool, str | None]:
                try:
                    info = get_plug_info(host, port=self.kasa_port, timeout=self.kasa_timeout)
                    return type(info.get("on")) is bool, str(info.get("alias") or host) if info.get("on") else None
                except Exception:
                    return False, None

            checked_any = True
            hosts = list(self.kasa_camera_plugs)
            if len(hosts) == 1:
                ok, alias = _probe_host(hosts[0])
                checked_any = ok
                if alias:
                    on_plugs.append(alias)
            else:
                with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                    for ok, alias in pool.map(_probe_host, hosts):
                        checked_any = checked_any and ok
                        if alias:
                            on_plugs.append(alias)
            return {"checked": checked_any, "anyOn": bool(on_plugs), "onPlugs": on_plugs}

        return {"checked": False, "anyOn": False, "onPlugs": []}

    def studio_idle_shutdown_tick(self, *, now: float | None = None, force_check: bool = False) -> dict:
        """Auto-power-off cameras & lights if left ON while idle for > studioIdleAutoShutdownMinutes."""
        if self.studio_idle_auto_shutdown_minutes <= 0:
            return {"action": "none", "reason": "disabled"}
        now_ts = time.monotonic() if now is None else float(now)
        with self._state_lock:
            busy = self._is_studio_busy_locked()
            if busy:
                self._plugs_on_idle_since = None
                return {"action": "none", "reason": "busy"}
            if (
                not force_check
                and self._last_idle_plug_check_mono is not None
                and (self._plugs_on_idle_since is None or now_ts < self._plugs_on_idle_since + self.studio_idle_auto_shutdown_minutes * 60)
                and (now_ts - self._last_idle_plug_check_mono) < self.studio_idle_check_interval_seconds
            ):
                return {"action": "none", "reason": "interval_not_elapsed"}
            self._last_idle_plug_check_mono = now_ts

        probe = self._check_kasa_any_on()
        if not probe.get("checked"):
            self._last_error = "Cannot verify plug state. Check power and idle deadline."
            return {"action": "none", "reason": "kasa_unchecked"}

        on_plugs = list(probe.get("onPlugs") or [])
        with self._state_lock:
            if self._is_studio_busy_locked():
                self._plugs_on_idle_since = None
                return {"action": "none", "reason": "busy"}
            self._last_observed_on_plugs = on_plugs
            if not probe.get("anyOn"):
                self._plugs_on_idle_since = None
                return {"action": "none", "reason": "all_off"}

            if self._plugs_on_idle_since is None:
                self._plugs_on_idle_since = now_ts
                return {"action": "tracking", "onPlugs": on_plugs, "idleSeconds": 0.0}

            idle_seconds = max(0.0, now_ts - self._plugs_on_idle_since)
            if idle_seconds < (self.studio_idle_auto_shutdown_minutes * 60.0):
                return {"action": "tracking", "onPlugs": on_plugs, "idleSeconds": idle_seconds}

        reason = (
            f"Studio left idle with {', '.join(on_plugs)} ON for "
            f"{idle_seconds / 60.0:.0f} min (limit {self.studio_idle_auto_shutdown_minutes:.0f} min)"
        )
        try:
            shutdown_res = self.cams_off()
        except RuntimeError as exc:
            self._last_error = f"Idle shutdown overdue: {exc}"
            return {"action": "none", "reason": "busy_during_shutdown"}
        with self._state_lock:
            self._plugs_on_idle_since = None
            self._last_observed_on_plugs = []
            self._last_auto_shutdown_at = _utc_now()
            self._last_auto_shutdown_reason = reason
        return {
            "action": "shutdown",
            "reason": reason,
            "onPlugs": on_plugs,
            "idleSeconds": idle_seconds,
            "shutdown": shutdown_res,
        }

    def _inspect_just_in_process(self) -> dict:
        """Return running PIDs and combined RSS (MB) for Just In Mac Lite NDI."""
        try:
            completed = subprocess.run(
                ["/bin/ps", "-eo", "pid=,rss=,comm="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("Just In process inspection failed")
        if completed.returncode or not completed.stdout.strip():
            raise RuntimeError("No process evidence")
        pids: list[int] = []
        total_kb = 0
        for line in (completed.stdout or "").splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid_s, rss_s, comm = parts
            if Path(comm).name.casefold() == "just in mac lite ndi":
                try:
                    pids.append(int(pid_s))
                    total_kb += int(rss_s)
                except ValueError:
                    continue
        return {
            "running": bool(pids),
            "pids": pids,
            "rssMB": round(total_kb / 1024.0, 1),
        }

    def _quit_just_in(self, *, force_after_seconds: float = 5.0, abort_check=None) -> dict:
        """Gracefully quit Just In Mac Lite NDI, falling back to SIGKILL if frozen."""
        if callable(abort_check) and abort_check():
            return {"ok": False, "aborted": True, "reason": "protected_state"}
        proc = self._inspect_just_in_process()
        if callable(abort_check) and abort_check():
            return {"ok": False, "aborted": True}
        if not proc["running"]:
            return {"ok": True, "alreadyClosed": True, "forced": False}
        if callable(abort_check) and abort_check():
            return {"ok": False, "aborted": True, "reason": "protected_state"}
        if not self._writers_idle():
            return {"ok": False, "aborted": True, "reason": "unknown_writer"}
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", 'tell application "Just In Mac Lite NDI" to quit'],
                capture_output=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

        deadline = time.monotonic() + max(0.0, float(force_after_seconds))
        while time.monotonic() < deadline:
            if callable(abort_check) and abort_check():
                return {"ok": False, "aborted": True, "reason": "protected_state"}
            if not self._inspect_just_in_process()["running"]:
                return {"ok": True, "alreadyClosed": False, "forced": False}
            time.sleep(0.25)

        if callable(abort_check) and abort_check():
            return {"ok": False, "aborted": True, "reason": "protected_state"}
        still = self._inspect_just_in_process()
        if not still["running"]:
            return {"ok": True, "alreadyClosed": False, "forced": False}

        if (not still.get("pids") or still["pids"] != proc["pids"] or not self._writers_idle()
                or (callable(abort_check) and abort_check())):
            return {"ok": False, "aborted": True, "reason": "ownership_changed"}
        for pid in still["pids"]:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return {"ok": not self._inspect_just_in_process()["running"], "forced": True, "killedPids": still["pids"]}

    def _writers_idle(self):
        probe = getattr(self.bridge, "_failed_stop_recovery_just_in", None)
        if not callable(probe) or self._is_just_in_protected():
            return False
        return probe()[1] is True

    def _idle_quit(self):
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "aborted": True}
        try:
            return self._quit_just_in(force_after_seconds=5.0, abort_check=self._is_just_in_protected)
        finally:
            self._op_lock.release()

    def just_in_guard_tick(self, *, now: float | None = None) -> dict:
        """Check Just In Mac RAM and idle duration; auto-quit only when NOT recording/flushing."""
        now_ts = time.monotonic() if now is None else float(now)
        with self._state_lock:
            if self._is_just_in_protected_locked():
                self._just_in_idle_since = None
                return {"action": "none", "reason": "busy"}

        proc = self._inspect_just_in_process()
        with self._state_lock:
            self._just_in_last_rss_mb = proc["rssMB"] if proc["running"] else 0.0
            if self._is_just_in_protected_locked():
                self._just_in_idle_since = None
                return {"action": "none", "reason": "busy"}
            if not proc["running"]:
                self._just_in_idle_since = None
                return {"action": "none", "reason": "not_running"}

            if self._just_in_idle_since is None:
                self._just_in_idle_since = now_ts

            idle_seconds = max(0.0, now_ts - self._just_in_idle_since)
            rss_mb = float(proc["rssMB"])
            reason: str | None = None
            if self.just_in_max_idle_memory_mb > 0 and rss_mb >= self.just_in_max_idle_memory_mb:
                reason = f"Just In Mac idle RAM {rss_mb:.0f} MB exceeded {self.just_in_max_idle_memory_mb:.0f} MB limit"
            elif self.just_in_max_idle_minutes > 0 and idle_seconds >= (self.just_in_max_idle_minutes * 60.0):
                reason = f"Just In Mac stayed idle for {idle_seconds / 60.0:.1f} min (limit {self.just_in_max_idle_minutes:.0f} min)"

        if reason:
            quit_res = self._idle_quit()
            if quit_res.get("aborted") or not quit_res.get("ok"):
                self._last_error = f"Idle quit blocked: {reason}"
                with self._state_lock:
                    self._just_in_idle_since = None
                return {"action": "none", "reason": "aborted_protected"}
            with self._state_lock:
                self._just_in_idle_since = None
                self._just_in_last_auto_quit_at = _utc_now()
                self._just_in_last_auto_quit_reason = reason
            return {"action": "quit", "reason": reason, "quit": quit_res, "rssMB": rss_mb, "idleSeconds": idle_seconds}
        return {"action": "none", "rssMB": rss_mb, "idleSeconds": idle_seconds}

    def _schedule_delayed_just_in_quit(self) -> None:
        delay = float(self.quit_just_in_after_stop_seconds)
        if delay <= 0:
            return
        with self._state_lock:
            self._quit_cancel.set()
            self._quit_cancel = threading.Event()
            cancel_event = self._quit_cancel

        def _worker() -> None:
            if cancel_event.wait(delay):
                return
            with self._state_lock:
                if self._is_just_in_protected_locked():
                    return
            self._idle_quit()

        self._quit_thread = threading.Thread(target=_worker, name="studio-justin-autoquit", daemon=True)
        self._quit_thread.start()

    def _power_kasa(self, on: bool) -> dict:
        if self.kasa_command:
            action = "on" if on else "off"
            groups = self.kasa_arm_groups if on else self.kasa_off_groups
            if not groups:
                groups = ["cameras"]

            def _run_group(group_name: str) -> tuple[str, dict]:
                try:
                    completed = subprocess.run(
                        [str(self.kasa_command), action, str(group_name)],
                        capture_output=True,
                        text=True,
                        timeout=25,
                        check=False,
                    )
                    return str(group_name), {
                        "ok": completed.returncode == 0,
                        "output": (completed.stdout or completed.stderr or "").strip(),
                    }
                except (OSError, subprocess.SubprocessError) as exc:
                    return str(group_name), {"ok": False, "error": str(exc)}

            group_results: dict[str, dict] = {}
            if len(groups) == 1:
                g, item = _run_group(str(groups[0]))
                group_results[g] = item
            else:
                with ThreadPoolExecutor(max_workers=len(groups)) as pool:
                    for g, item in pool.map(_run_group, [str(x) for x in groups]):
                        group_results[g] = item

            warnings: list[str] = []
            required_ok = True
            for group in groups:
                g = str(group)
                item = group_results[g]
                if not item.get("ok"):
                    if g in self.kasa_optional_groups:
                        warnings.append(f"Optional Kasa group '{g}' did not confirm {action.upper()}")
                    else:
                        required_ok = False
            result: dict = {
                "ok": required_ok,
                "via": "command",
                "desiredOn": on,
                "groups": group_results,
            }
            if len(groups) == 1:
                only = group_results[str(groups[0])]
                if "output" in only:
                    result["output"] = only["output"]
                if "error" in only:
                    result["error"] = only["error"]
            elif not required_ok:
                failed = [g for g, r in group_results.items() if not r.get("ok") and g not in self.kasa_optional_groups]
                result["error"] = f"Kasa failed for {', '.join(failed)}"
            if warnings:
                result["warnings"] = warnings
            if not on and required_ok:
                status = self._check_kasa_any_on()
                if not status["checked"] or status["anyOn"]:
                    return {**result, "ok": False, "error": "Kasa OFF was not verified"}
            return result
        if not self.kasa_camera_plugs:
            return {"ok": False, "error": "No plugs configured"}
        return set_plugs(
            self.kasa_camera_plugs,
            on,
            port=self.kasa_port,
            timeout=self.kasa_timeout,
        )

    def _send_midi_toggle(self) -> dict:
        if not self.midi_enabled:
            return {"ok": True, "skipped": True, "reason": "RØDECaster MIDI disabled"}
        return send_coremidi_cc(
            match=self.midi_match,
            channel=self.midi_channel,
            cc=self.midi_cc,
            value=self.midi_value,
            helper_path=self.midi_helper_path,
        )

    def _launch_app(self, app_path: str) -> bool:
        try:
            completed = subprocess.run(
                ["/usr/bin/open", app_path],
                capture_output=True,
                timeout=10,
                check=False,
            )
            return completed.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _ensure_just_in_ready(self, wait_seconds: float = 25.0) -> bool:
        self._launch_app(self.just_in_app)
        deadline = time.monotonic() + max(1.0, wait_seconds)
        while time.monotonic() < deadline:
            try:
                self.bridge.api.all_channels()
                return True
            except Exception:
                time.sleep(0.25)
        return False

    def _check_fx30_warm(self, *, trigger_warm: bool = False, timeout: float = 45.0) -> dict:
        url = f"{self.fx30_base_url}/record/warm" if trigger_warm else f"{self.fx30_base_url}/record/status"
        method = "POST" if trigger_warm else "GET"
        try:
            data = _http_json(url, method=method, timeout=timeout)
        except (OSError, URLError, ValueError) as exc:
            return {"ok": False, "error": f"FX30 bridge unreachable: {exc}"}

        if trigger_warm:
            results = data.get("cameraResults") or []
            warm_ok = data.get("ok") is True and len(results) == 3 and all(
                item.get("ok") and item.get("warmConnection") for item in results
            )
            return {"ok": warm_ok, "cameraResults": results, "error": None if warm_ok else data.get("error") or "FX30 warm incomplete"}

        cams = [c for c in (data.get("cameraStatus") or []) if c.get("enabled", True)]
        warm_ok = len(cams) == len({c.get("id") for c in cams}) == 3 and all(c.get("warmConnection") is True for c in cams)
        return {"ok": warm_ok, "cards": data.get("cardStatus", {}), "cameraStatus": cams, "error": None if warm_ok else "One or more FX30 cameras are not warm"}

    def _verify_cards(self, snapshot):
        """Require a recent idle card check and reserve the configured recording duration."""
        target = self.bridge.storage_manager.target_hours * 60
        ids = [cam.get("id") for cam in snapshot.get("cameraStatus", [])]
        if len(set(ids)) != 3 or not all(ids) or not math.isfinite(target) or target <= 0:
            raise RuntimeError("Invalid Sony recorder set or capacity target")
        for camera in ids:
            card = snapshot.get("cards", {}).get(camera) or {}
            age = time.time() - float(card.get("checkedAt", 0))
            minutes = [slot.get("remainingMinutes") for slot in card.get("slots", [])]
            if (card.get("ok") is not True or card.get("stale") is not False
                    or card.get("recording") is not False or card.get("remainingTimeUnit") != "minutes"
                    or not 0 <= age <= 900 or not minutes or not all(
                        type(m) in (int, float) and math.isfinite(m) and m >= target for m in minutes)):
                raise RuntimeError(f"Check cards for {camera} on the FX30 page and verify remaining minutes")

    def _run_zowie_check(self, *, fix: bool) -> dict:
        if not self.zowie_enabled:
            return {"ok": True, "skipped": True}
        cfg_path = Path(self.zowie_config_path).expanduser()
        if not cfg_path.is_file():
            return {"ok": False, "error": f"Zowie config not found: {cfg_path}"}
        try:
            fx30_dir = cfg_path.parent
            if str(fx30_dir) not in sys.path:
                sys.path.insert(0, str(fx30_dir))
            import zowie_guard  # type: ignore

            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            results = zowie_guard.guard_configured_devices(cfg, verify_only=not fix)
            return {"ok": True, "devices": results}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _obs_try(self, request_type: str) -> dict:
        if not self.obs_control_enabled:
            return {"ok": True, "skipped": True}
        try:
            from v4_bridge import obs_request

            data = obs_request(
                self.bridge.obs_host,
                self.bridge.obs_port,
                self.bridge.obs_timeout,
                request_type,
                self.bridge.obs_password,
            )
            return {"ok": True, "response": data}
        except Exception as exc:
            return {"ok": False, "warning": f"Optional OBS {request_type} skipped: {exc}"}

    def arm(self, *, skip_cameras: bool = False, synchronous: bool = False) -> dict:
        """Power camera plugs, warm FX30 + verify Zowie 4K (parallel), open Just In, and prepare V4."""
        if self._state == "arming":
            return {"ok": True, "action": "arm", "alreadyArming": True, **self.status()}
        with self.exclusive(), self._state_lock:
            if self._write_error or self._midi["state"] == "unknown" or self._rodecaster_midi_active:
                raise RuntimeError("Check physical REC and timer before ARM")
            if self.bridge.recording or self._state in {"starting", "recording", "stopping", "shutting_down"}:
                raise RuntimeError(f"Cannot ARM while studio is {self._state}")
            if self._state == "arming":
                return {"ok": True, "action": "arm", "alreadyArming": True, **self.status()}
            self._cancel_delayed_quit()
            self._plugs_on_idle_since = None
            self._skip_cameras_active = bool(skip_cameras)
            self._arm_generation += 1
            generation = self._arm_generation
            self._set_state("arming", "starting", "Starting studio ARM preflight…")

        if synchronous:
            return self._execute_arm(skip_cameras=skip_cameras, generation=generation)

        self._arm_thread = threading.Thread(
            target=self._execute_arm,
            kwargs={"skip_cameras": skip_cameras, "generation": generation},
            name="studio-orchestrator-arm",
            daemon=True,
        )
        self._arm_thread.start()
        return {"ok": True, "action": "arm", **self.status()}

    def _warm_fx30_until_ready(self) -> dict:
        """Check FX30 warm status; launch bridge if needed and poll until warm or arm_wait_seconds."""
        fx30_check = self._check_fx30_warm(trigger_warm=False, timeout=5.0)
        if fx30_check.get("ok"):
            return fx30_check
        launcher = Path(self.fx30_arm_launcher)
        if "unreachable" in str(fx30_check.get("error", "")).lower() and launcher.is_file():
            subprocess.run([str(launcher)], capture_output=True, timeout=15, check=False)
            time.sleep(2.0)
        deadline = time.monotonic() + self.arm_wait_seconds
        warm_res = {"ok": False, "error": "FX30 warm timed out"}
        while time.monotonic() < deadline:
            warm_res = self._check_fx30_warm(trigger_warm=True, timeout=30.0)
            if warm_res.get("ok"):
                break
            time.sleep(1.5)
        return warm_res

    def _execute_arm(self, *, skip_cameras: bool = False, generation: int | None = None) -> dict:
        receipt: dict = {"action": "arm", "skipCameras": bool(skip_cameras), "startedAt": _utc_now()}
        try:
            if not skip_cameras and (self.kasa_camera_plugs or self.kasa_command):
                power_label = (
                    "Powering on cameras & studio lights…"
                    if "lights" in self.kasa_arm_groups
                    else "Powering on camera smart plugs…"
                )
                self._set_state("arming", "camera_power", power_label)
                kasa_res = self._power_kasa(True)
                receipt["kasa"] = kasa_res
                if not kasa_res.get("ok"):
                    raise RuntimeError(f"Camera smart plugs did not confirm ON: {kasa_res.get('error') or kasa_res}")

            if not skip_cameras:
                # Run Sony FX30 warm (vlan0) and ZowieBox 4K verification (en0) IN PARALLEL.
                # Both MUST complete strictly BEFORE opening Just In Mac (B11 invariant).
                if self.zowie_enabled:
                    self._set_state(
                        "arming",
                        "fx30_warm",
                        "Warming Sony FX30s & verifying ZowieBox 4K streams (parallel)…",
                    )

                    def _timed_fx30() -> tuple[dict, float]:
                        return self._warm_fx30_until_ready(), time.monotonic()

                    def _timed_zowie() -> tuple[dict, float]:
                        return self._run_zowie_check(fix=True), time.monotonic()

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fx30_future = pool.submit(_timed_fx30)
                        zowie_future = pool.submit(_timed_zowie)
                        fx30_res, fx30_done_at = fx30_future.result()
                        zowie_res, zowie_done_at = zowie_future.result()
                    receipt["fx30"] = fx30_res
                    receipt["zowie"] = zowie_res
                    if not fx30_res.get("ok"):
                        dup_routes = detect_duplicate_subnet_routes("192.168.50")
                        if dup_routes:
                            receipt["subnetRouteConflict"] = dup_routes
                            raise RuntimeError(
                                f"FX30 cameras not warm ({fx30_res.get('error')}) — duplicate routes on "
                                f"192.168.50.0/24 ({', '.join(dup_routes)}); disable Wi-Fi so VLAN traffic uses vlan0"
                            )
                        raise RuntimeError(f"FX30 cameras not warm: {fx30_res.get('error')}")
                    if not zowie_res.get("ok"):
                        # Cold-boot recovery: Zowie check may have timed out before FX30s finished booting.
                        self._set_state("arming", "zowie_guard", "Re-checking ZowieBox 4K now that FX30s are warm…")
                        zowie_res = self._run_zowie_check(fix=True)
                        receipt["zowie"] = zowie_res
                        if not zowie_res.get("ok"):
                            raise RuntimeError(f"ZowieBox 4K check failed: {zowie_res.get('error')}")
                    elif zowie_done_at < fx30_done_at:
                        # Zowie finished before cameras finished booting; confirm HDMI hot-plug
                        # did not reset any ZowieBox to 1080p before launching Just In Mac (B11).
                        post_verify = self._run_zowie_check(fix=False)
                        if not post_verify.get("ok"):
                            zowie_res = self._run_zowie_check(fix=True)
                            receipt["zowie"] = zowie_res
                            if not zowie_res.get("ok"):
                                raise RuntimeError(f"ZowieBox 4K check failed: {zowie_res.get('error')}")
                else:
                    self._set_state("arming", "fx30_warm", "Waiting for Sony FX30 cameras to boot & warm…")
                    fx30_res = self._warm_fx30_until_ready()
                    receipt["fx30"] = fx30_res
                    if not fx30_res.get("ok"):
                        dup_routes = detect_duplicate_subnet_routes("192.168.50")
                        if dup_routes:
                            receipt["subnetRouteConflict"] = dup_routes
                            raise RuntimeError(
                                f"FX30 cameras not warm ({fx30_res.get('error')}) — duplicate routes on "
                                f"192.168.50.0/24 ({', '.join(dup_routes)}); disable Wi-Fi so VLAN traffic uses vlan0"
                            )
                        raise RuntimeError(f"FX30 cameras not warm: {fx30_res.get('error')}")

            # Open Just In Mac AFTER cameras & Zowies are live so all 3 4K NDI feeds
            # are already active the instant Just In connects (avoids cold-boot blank channel).
            self._set_state("arming", "launching_apps", "Opening Just In Mac Lite NDI…")
            if self.launch_obs_on_arm:
                threading.Thread(target=self._launch_app, args=(self.obs_app,), daemon=True).start()
            if not self._ensure_just_in_ready(wait_seconds=25.0):
                raise RuntimeError("Just In Mac Lite NDI did not answer on port 8080")

            self._set_state("arming", "preparing_v4", "Preparing V4 channels, SSD, and RØDECaster…")
            discover = getattr(self.bridge, "discover", None)
            prep = discover() if callable(discover) else self.bridge.prepare()
            receipt["v4Prepare"] = prep

            if prep.get("rodecaster_usb_detected") is not True:
                raise RuntimeError("RØDECaster USB missing. Check physical power and reconnect.")
            receipt["rodecasterAutoConfirm"] = {"ok": False, "skipped": True,
                                                "reason": "USB does not establish remaining minutes"}
            if prep.get("capacityRequired"):
                raise RuntimeError("Confirm remaining minutes from the RØDECaster screen and ARM again.")

            receipt["ok"] = True
            receipt["completedAt"] = _utc_now()
            mode_note = " (NO CAMERAS — Just In + Audio only)" if skip_cameras else ""
            with self._state_lock:
                self._last_receipt = receipt
                if generation is None or (self._arm_generation == generation and self._state == "arming"):
                    self._set_state("armed", "ready", f"ARMED — ready to record{mode_note}.")
            return receipt
        except Exception as exc:
            receipt["ok"] = False
            receipt["error"] = str(exc)
            receipt["failedAt"] = _utc_now()
            with self._state_lock:
                self._last_receipt = receipt
                if generation is None or (self._arm_generation == generation and self._state == "arming"):
                    self._set_state("arm_failed", "failed", str(exc), error=str(exc))
            return receipt

    def record(self, *, skip_cameras: bool = False, proposed_filename: str = "") -> dict:
        """Start synchronized studio recording across V4 (Just In + CoreAudio), FX30, and RØDECaster MIDI."""
        acquired = self._op_lock.acquire(blocking=False)
        if not acquired:
            raise RuntimeError("Another studio operation is already in progress")

        previous_state = "standby"
        previous_phase = "standby"
        previous_detail = ""
        try:
            with self._state_lock:
                if self._maintenance or self._write_error or self._midi["state"] == "unknown" or self._rodecaster_midi_active:
                    raise RuntimeError("Resolve maintenance or recorder recovery before starting")
                if self._cameras_started_in_session and not skip_cameras:
                    raise RuntimeError("FX30 session unresolved")
                if self.bridge.recording or self._state == "recording":
                    raise RuntimeError("A studio recording is already active")
                if self._state == "arming":
                    raise RuntimeError("Studio ARM is still in progress; wait for ARMED before pressing RECORD")
                if self._state in {"starting", "stopping", "shutting_down"}:
                    raise RuntimeError(f"Studio is busy ({self._state}); wait for the active operation to complete")
                previous_state = self._state
                previous_phase = self._phase
                previous_detail = self._detail
                self._cancel_delayed_quit()
                self._plugs_on_idle_since = None
                self._set_state("starting", "starting", "Starting studio recorders…")
            receipt: dict = {
                "action": "record",
                "skipCameras": bool(skip_cameras),
                "startedAt": _utc_now(),
            }

            if not skip_cameras:
                if self.zowie_enabled:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fx30_fut = pool.submit(self._check_fx30_warm, trigger_warm=False, timeout=5.0)
                        zowie_fut = pool.submit(self._run_zowie_check, fix=False)
                        fx30_check = fx30_fut.result()
                        zowie_res = zowie_fut.result()
                    receipt["zowie"] = zowie_res
                    if not fx30_check.get("ok"):
                        raise RuntimeError(
                            "FX30 cameras are not warm. Press ARM, or use Record Without FX30s if cameras are unavailable."
                        )
                    if not zowie_res.get("ok"):
                        raise RuntimeError(f"ZowieBox 4K check failed: {zowie_res.get('error')}")
                else:
                    fx30_check = self._check_fx30_warm(trigger_warm=False, timeout=5.0)
                    if not fx30_check.get("ok"):
                        raise RuntimeError(
                            "FX30 cameras are not warm. Press ARM, or use Record Without FX30s if cameras are unavailable."
                        )

            if not skip_cameras and hasattr(self.bridge, "config"):
                self._verify_cards(fx30_check)
                self._expected_camera_ids = {row["id"] for row in fx30_check["cameraStatus"]}
            if skip_cameras and self.zowie_enabled:
                receipt["zowie"] = self._run_zowie_check(fix=False)
                if receipt["zowie"].get("ok") is not True:
                    raise RuntimeError("Required 4K NDI verification failed")
            # Step 1: Start V4 (CoreAudio 4-stem WAV + Just In Channel1-3).
            # If this fails, zero independent recorders (FX30 / MIDI / OBS) are touched.
            previous_session = self._take_id, self._partial, self._skip_cameras_active
            self._take_id = uuid.uuid4().hex
            self._partial = True
            self._skip_cameras_active = skip_cameras
            self._persist_session_flags()
            receipt["takeId"] = self._take_id
            start = getattr(self.bridge, "_start_recording", self.bridge.start_recording)
            receipt["v4"] = start(proposed_filename)
            with ThreadPoolExecutor(max_workers=2) as pool:
                midi = pool.submit(self._midi_dispatch, "start")
                fx = None if skip_cameras else pool.submit(self._fx_transition, "start")
                receipt["obs"] = self._optional_obs("StartRecord")
                receipt["rodecasterMidi"] = midi.result()
                receipt["fx30"] = fx.result() if fx else {"ok": True, "skipped": True}
            receipt["ok"] = all(receipt[key].get("ok") is True for key in ("v4", "fx30", "rodecasterMidi"))
            self._partial = not receipt["ok"]

            detail = (
                "RECORDING (Just In + CoreAudio + RØDECaster — FX30 skipped)"
                if skip_cameras
                else "RECORDING (FX30 + Just In + CoreAudio + RØDECaster)"
            )
            with self._state_lock:
                if self._partial:
                    detail = "PARTIAL RECORDING — preserve footage, check REC and use controlled STOP"
                    receipt["error"] = detail
                self._obs_started_in_session = self.obs_control_enabled
                self._skip_cameras_active = bool(skip_cameras)
                self._last_receipt = receipt
                self._set_state("recording", "recording", detail)
            self._persist_session_flags()
            return receipt
        except Exception:
            with self._state_lock:
                if self._state == "starting":
                    if self.bridge.recording:
                        self._set_state("recording", "recording", "Recording active (partial start)")
                    else:
                        self._set_state(previous_state, previous_phase, previous_detail)
            if not self.bridge.recording and "previous_session" in locals() and not self._write_error:
                self._take_id, self._partial, self._skip_cameras_active = previous_session
                self._persist_session_flags()
            raise
        finally:
            self._op_lock.release()

    def stop(self, *, defer_upload: bool = False) -> dict:
        """Stop all active recorders safely with guaranteed single RØDECaster MIDI toggle."""
        with self._state_lock:
            if self._state == "stopping":
                return {
                    "ok": True,
                    "action": "stop",
                    "alreadyStopping": True,
                    **self.status(),
                }

        with self._op_lock:
            with self._state_lock:
                if self._state == "stopping":
                    return {
                        "ok": True,
                        "action": "stop",
                        "alreadyStopping": True,
                        **self.status(),
                    }
                bridge_was_recording = bool(self.bridge.recording)
                was_recording = bool(bridge_was_recording or self._state == "recording")
                send_midi = bool(self._rodecaster_midi_active)
                stop_fx30 = bool(self._cameras_started_in_session)
                stop_obs = bool(self._obs_started_in_session)
                if not was_recording and not send_midi and not stop_fx30 and not stop_obs:
                    if self._midi["state"] == "unknown":
                        return {"ok": False, "error": "Check physical REC light and timer", **self.status()}
                    return {
                        "ok": True,
                        "action": "stop",
                        "alreadyStopped": True,
                        **self.status(),
                    }
                if self._state == "arming" and not bridge_was_recording:
                    raise RuntimeError("Cannot STOP while studio ARM is in progress; wait for ARM to finish")
                self._set_state("stopping", "stopping", "Stopping recorders and protecting delivery…")

            receipt = {"action": "stop", "takeId": self._take_id, "stoppedAt": _utc_now()}
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    midi = pool.submit(self._midi_dispatch, "stop")
                    fx = pool.submit(self._fx_transition, "stop") if stop_fx30 and not self._write_error else None
                    receipt["obs"] = self._optional_obs("StopRecord") if stop_obs else {"skipped": True}
                    self._obs_started_in_session = False
                    receipt["rodecasterMidi"] = midi.result()
                    try:
                        receipt["fx30"] = fx.result() if fx else {"ok": not stop_fx30, "skipped": True}
                    except RuntimeError as exc:
                        receipt["fx30"] = {"ok": False, "error": str(exc)}

                # 4. Stop V4 (Just In Channel1-3 + CoreAudio 4-stem WAV + auto post-record upload)
                # only if V4 itself is recording; retrying STOP for leftover MIDI/FX30 when V4
                # already stopped must not hit a closed Just In instance or corrupt capacity state.
                self._partial |= not (receipt["rodecasterMidi"].get("ok") and receipt["fx30"].get("ok"))
                if bridge_was_recording:
                    stop = getattr(self.bridge, "_stop_recording", self.bridge.stop_recording)
                    receipt["v4"] = stop(defer_upload=True) if defer_upload else stop()
                else:
                    receipt["v4"] = {"ok": True, "alreadyStopped": True, "skipped": True}
                receipt["ok"] = all(receipt[key].get("ok") is True for key in ("v4", "fx30", "rodecasterMidi"))
                self._partial = self._partial or not receipt["ok"]
                if not self._write_error:
                    self._persist_session_flags()
                if defer_upload:
                    receipt["uploadDeferred"] = True
                with self._state_lock:
                    self._last_receipt = receipt
                    self._plugs_on_idle_since = None
                    if bridge_was_recording and defer_upload:
                        detail = "Stopped — post-record upload deferred."
                    elif bridge_was_recording:
                        detail = "Stopped — post-record proxies and LucidLink upload queued."
                    else:
                        detail = "Stopped remaining studio recorders."
                    if not receipt["ok"]:
                        detail = "STOP incomplete. Check physical REC light, timer and camera states."
                        receipt["error"] = detail
                    self._set_state("standby", "standby" if receipt["ok"] else "attention", detail)
                if bridge_was_recording and not defer_upload:
                    self._schedule_delayed_just_in_quit()
                return receipt
            except Exception as exc:
                # Never leave the orchestrator permanently wedged in "stopping" (I1/I8).
                receipt["ok"] = False
                receipt["error"] = str(exc)
                with self._state_lock:
                    self._last_receipt = receipt
                    fallback_state = "recording" if self.bridge.recording else "standby"
                    self._set_state(fallback_state, "stop_failed", f"STOP failed: {exc}", error=str(exc))
                raise

    def _post_record_state(self) -> str:
        """Read current V4 post-record state from real Bridge.post_status (or test double)."""
        try:
            pr = getattr(self.bridge, "post_status", None)
            if isinstance(pr, dict):
                return str(pr.get("state") or "").lower()
            pr_legacy = getattr(self.bridge, "post_record", None)
            if isinstance(pr_legacy, dict):
                return str(pr_legacy.get("state") or "").lower()
            status_fn = getattr(self.bridge, "post_record_status", None)
            if callable(status_fn):
                st = status_fn() or {}
                return str(st.get("state") or "").lower()
        except Exception:
            pass
        return ""

    def _post_record_active(self) -> bool:
        return self._post_record_state() not in {"", "idle", "complete", "failed", "cancelled", "attention"}

    def cams_off(self) -> dict:
        """Safety-gated studio shutdown (quits Just In, powers cameras + lights off; LucidLink upload continues)."""
        acquired = self._op_lock.acquire(blocking=False)
        if not acquired:
            raise RuntimeError("Shut Down Studio blocked: another studio operation is in progress")

        previous_state = "standby"
        previous_phase = "standby"
        previous_detail = ""
        just_in_was_quit = False
        try:
            with self._state_lock:
                if self.bridge.recording or self._state in {"arming", "starting", "recording", "stopping", "shutting_down"}:
                    raise RuntimeError(f"Shut Down Studio blocked: studio is busy ({self._state})")
                cameras_were_started = bool(self._cameras_started_in_session)
                previous_state = self._state
                previous_phase = self._phase
                previous_detail = self._detail
                self._set_state("shutting_down", "shutting_down", "Checking recorders before studio shutdown…")

            if self._rodecaster_midi_active or self._midi["state"] == "unknown":
                raise RuntimeError("RØDECaster recording session is still active or unknown. Check REC and timer.")
            if self._is_just_in_protected():
                raise RuntimeError("Shut Down Studio blocked: protected or unknown writer")
            audio_rec = getattr(self.bridge, "audio_backup", None)
            if audio_rec is not None:
                try:
                    if audio_rec.status().get("recording") is not False:
                        raise RuntimeError("CoreAudio recording is active or unknown")
                except Exception as exc:
                    raise RuntimeError(f"CoreAudio recording is active or unknown: {exc}") from exc
            elif hasattr(self.bridge, "audio_backup_enabled"):
                raise RuntimeError("CoreAudio unavailable")
            url = self.fx30_base_url + "/record/power/"
            try:
                reserved = _http_json(url + "reserve", method="POST", timeout=18)
                token = reserved.get("token")
                states = reserved.get("cameras") or {}
                if (reserved.get("ok") is not True or not isinstance(token, str) or not token or
                        len(states) != 3 or set(states.values()) != {"idle"}):
                    raise ValueError("Incomplete idle evidence")
            except Exception as exc:
                raise RuntimeError(f"FX30 bridge did not confirm idle ({exc})") from exc
            try:
                self._camera_states = states
                self._cameras_started_in_session = False
                self._persist_session_flags()
                just_in_quit = self._quit_just_in(force_after_seconds=5.0, abort_check=self._is_just_in_protected)
                if just_in_quit.get("ok") is not True or just_in_quit.get("aborted") or just_in_quit.get("deferred"):
                    raise RuntimeError("Just In quit was not confirmed")
                just_in_was_quit = True
                valid = _http_json(url + "validate", method="POST", payload={"token": token}, timeout=2)
                if valid.get("ok") is not True or self._is_just_in_protected():
                    raise RuntimeError("Power reservation or writer ownership changed")
                kasa_res = self._power_kasa(False)
            finally:
                released = _http_json(url + "release", method="POST", payload={"token": token}, timeout=2)
                if released.get("ok") is not True:
                    raise RuntimeError("Reconcile FX30 interlock")
            lucid_continuing = self._post_record_active()
            receipt = {
                "action": "cams-off",
                "justInQuit": just_in_quit,
                "kasa": kasa_res,
                "lucidLinkContinuing": lucid_continuing,
                "ok": bool(kasa_res.get("ok")),
                "at": _utc_now(),
            }
            with self._state_lock:
                self._last_receipt = receipt
            if not kasa_res.get("ok"):
                raise RuntimeError(f"Shut Down Studio failed: {kasa_res.get('error') or kasa_res}")
            if not just_in_quit.get("deferred"):
                self._cancel_delayed_quit()
            with self._state_lock:
                self._cameras_started_in_session = False
                self._plugs_on_idle_since = None
                self._last_observed_on_plugs = []
            self._persist_session_flags()
            what = "cameras & lights" if "lights" in self.kasa_off_groups else "cameras"
            detail = (
                f"Studio shut down ({what} off) — LucidLink transfer continuing in background."
                if lucid_continuing
                else f"Studio shut down ({what} off)."
            )
            self._set_state("standby", "standby", detail)
            return receipt
        except Exception:
            with self._state_lock:
                if self._state == "shutting_down":
                    if just_in_was_quit:
                        self._set_state("standby", "standby", "Just In quit; camera shutdown failed.")
                    else:
                        self._set_state(previous_state, previous_phase, previous_detail)
            raise
        finally:
            self._op_lock.release()
