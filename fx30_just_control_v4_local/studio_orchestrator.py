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


_MIDI_DEFINITE_NOT_SENT_MARKERS = (
    "helper binary is unavailable",
    "no matching coremidi destination",
    "invalid midi channel",
    "midiclientcreate failed",
    "midioutputportcreate failed",
    "midipacketlistadd failed",
)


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
    if midi_result.get("ok"):
        return False
    err = str(midi_result.get("error") or "").lower()
    return any(marker in err for marker in _MIDI_DEFINITE_NOT_SENT_MARKERS)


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
        return {"ok": False, "error": "coremidi_send helper binary is unavailable"}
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
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}

    raw = (completed.stdout or "").strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {"ok": completed.returncode == 0, "stdout": raw}
    if completed.returncode != 0 and parsed.get("ok") is not False:
        parsed["ok"] = False
        parsed.setdefault("error", (completed.stderr or raw or f"exit {completed.returncode}").strip())
    return parsed


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None, timeout: float = 10.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with _DIRECT_HTTP_OPENER.open(req, timeout=float(timeout)) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body) if body.strip() else {"ok": True}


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
        if self.enabled and (self.just_in_guard_enabled or self.studio_idle_auto_shutdown_minutes > 0):
            self._start_just_in_guard()

    def _restore_session_flags(self) -> None:
        """Restore crash-critical hardware session flags (I1 MIDI parity & I2 FX30 power guard)."""
        sm = getattr(self.bridge, "storage_manager", None)
        state_fn = getattr(sm, "_state", None)
        if not callable(state_fn):
            return
        try:
            persisted = state_fn() or {}
        except Exception:
            return
        sess = persisted.get("orchestratorSession")
        if not isinstance(sess, dict):
            return
        with self._state_lock:
            self._rodecaster_midi_active = bool(sess.get("rodecasterMidiActive", False))
            self._cameras_started_in_session = bool(sess.get("camerasStarted", False))
            self._obs_started_in_session = bool(sess.get("obsStarted", False))
            self._skip_cameras_active = bool(sess.get("skipCameras", False))
            if self._rodecaster_midi_active or self._cameras_started_in_session:
                self._detail = (
                    "Recovered active hardware session after restart — press STOP before shutting down."
                )

    def _persist_session_flags(self) -> None:
        """Atomically persist hardware session flags via bridge._persist_runtime_state outside _state_lock (I1/I2/I6)."""
        persist = getattr(self.bridge, "_persist_runtime_state", None)
        if not callable(persist):
            return
        with self._state_lock:
            payload = {
                "rodecasterMidiActive": bool(self._rodecaster_midi_active),
                "camerasStarted": bool(self._cameras_started_in_session),
                "obsStarted": bool(self._obs_started_in_session),
                "skipCameras": bool(self._skip_cameras_active),
                "updatedAt": _utc_now(),
            }
        try:
            persist("orchestratorSession", payload)
        except Exception:
            pass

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
        if self._post_record_state() == "waiting_for_files":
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
            or self._rodecaster_midi_active
            or self._cameras_started_in_session
        )

    def status(self) -> dict:
        with self._state_lock:
            return {
                "enabled": self.enabled,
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
            while not self._guard_stop.wait(self.just_in_guard_interval_seconds):
                if self.just_in_guard_enabled:
                    try:
                        self.just_in_guard_tick()
                    except Exception:
                        pass
                if self.studio_idle_auto_shutdown_minutes > 0:
                    try:
                        self.studio_idle_shutdown_tick()
                    except Exception:
                        pass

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
                return str(group_name), found, True

            checked_any = False
            if len(groups) == 1:
                _, found, ok = _status_group(str(groups[0]))
                checked_any = ok
                on_plugs.extend(found)
            else:
                with ThreadPoolExecutor(max_workers=len(groups)) as pool:
                    for _, found, ok in pool.map(_status_group, [str(x) for x in groups]):
                        checked_any = checked_any or ok
                        on_plugs.extend(found)
            return {"checked": checked_any, "anyOn": bool(on_plugs), "onPlugs": on_plugs}

        if self.kasa_camera_plugs:
            def _probe_host(host: str) -> tuple[bool, str | None]:
                try:
                    info = get_plug_info(host, port=self.kasa_port, timeout=self.kasa_timeout)
                    return True, str(info.get("alias") or host) if info.get("on") else None
                except Exception:
                    return False, None

            checked_any = False
            hosts = list(self.kasa_camera_plugs)
            if len(hosts) == 1:
                ok, alias = _probe_host(hosts[0])
                checked_any = ok
                if alias:
                    on_plugs.append(alias)
            else:
                with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                    for ok, alias in pool.map(_probe_host, hosts):
                        checked_any = checked_any or ok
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
                and (now_ts - self._last_idle_plug_check_mono) < self.studio_idle_check_interval_seconds
            ):
                return {"action": "none", "reason": "interval_not_elapsed"}
            self._last_idle_plug_check_mono = now_ts

        probe = self._check_kasa_any_on()
        if not probe.get("checked"):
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
        except RuntimeError:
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
            return {"running": False, "pids": [], "rssMB": 0.0}
        pids: list[int] = []
        total_kb = 0
        for line in (completed.stdout or "").splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid_s, rss_s, comm = parts
            if "just in mac" in comm.lower():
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
        if not proc["running"]:
            return {"ok": True, "alreadyClosed": True, "forced": False}
        if callable(abort_check) and abort_check():
            return {"ok": False, "aborted": True, "reason": "protected_state"}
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

        for pid in still["pids"]:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return {"ok": True, "alreadyClosed": False, "forced": True, "killedPids": still["pids"]}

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
            quit_res = self._quit_just_in(force_after_seconds=5.0, abort_check=self._is_just_in_protected)
            if quit_res.get("aborted"):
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
            self._quit_just_in(force_after_seconds=5.0, abort_check=self._is_just_in_protected)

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
            return result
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
            warm_ok = bool(data.get("ok")) and bool(results) and all(
                item.get("ok") and item.get("warmConnection") for item in results
            )
            return {"ok": warm_ok, "cameraResults": results, "error": None if warm_ok else data.get("error") or "FX30 warm incomplete"}

        cams = [c for c in (data.get("cameraStatus") or []) if c.get("enabled", True)]
        warm_ok = bool(cams) and all(c.get("warmConnection") for c in cams)
        return {"ok": warm_ok, "cameraStatus": cams, "error": None if warm_ok else "One or more FX30 cameras are not warm"}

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
        with self._state_lock:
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
                self._launch_app(self.obs_app)
            if not self._ensure_just_in_ready(wait_seconds=25.0):
                raise RuntimeError("Just In Mac Lite NDI did not answer on port 8080")

            self._set_state("arming", "preparing_v4", "Preparing V4 channels, SSD, and RØDECaster…")
            prep = self.bridge.prepare()
            receipt["v4Prepare"] = prep

            if self.auto_confirm_rodecaster_on_arm:
                if prep.get("rodecaster_usb_detected") is True and hasattr(self.bridge, "confirm_rodecaster_capacity"):
                    confirm_res = self.bridge.confirm_rodecaster_capacity(
                        self.auto_confirm_rodecaster_minutes,
                        "Auto-confirmed on Studio ARM (RODECaster USB detected)",
                    )
                    receipt["rodecasterAutoConfirm"] = {"ok": True, "result": confirm_res}
                else:
                    receipt["rodecasterAutoConfirm"] = {
                        "ok": False,
                        "skipped": True,
                        "reason": "RODECaster USB not detected during ARM",
                    }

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

            # Step 1: Start V4 (CoreAudio 4-stem WAV + Just In Channel1-3).
            # If this fails, zero independent recorders (FX30 / MIDI / OBS) are touched.
            v4_res = self.bridge.start_recording(proposed_filename)
            receipt["v4"] = v4_res

            # Steps 2–4 in PARALLEL: FX30 SD + CoreMIDI CC17 + optional OBS StartRecord
            # minimizes start-time skew across all independent hardware recorders.
            def _start_fx30() -> tuple[dict, bool]:
                if skip_cameras:
                    return {"ok": True, "skipped": True}, False
                try:
                    res = _http_json(f"{self.fx30_base_url}/record/start", method="POST", timeout=20.0)
                    started = bool(res.get("ok", True))
                except Exception as exc:
                    # Only ECONNREFUSED proves FX30 never received /record/start; timeouts or
                    # partial failures may have started 1+ cameras, so keep cameras_started=True
                    # so STOP sends idempotent /record/stop and cams_off() fails closed (I2).
                    started = not _is_connection_refused(exc)
                    res = {"ok": False, "error": str(exc), **({"uncertain": True} if started else {})}
                if started:
                    with self._state_lock:
                        self._cameras_started_in_session = True
                    self._persist_session_flags()
                return res, started

            def _start_midi() -> tuple[dict, bool]:
                with self._state_lock:
                    already_active = bool(self._rodecaster_midi_active)
                if already_active:
                    # Previous STOP's MIDI toggle definitively failed to send, so RØDECaster
                    # is still recording; sending CC17 now would toggle it OFF (I1 parity!).
                    return {"ok": True, "skipped": True, "reason": "RØDECaster MIDI already active"}, True
                try:
                    res = self._send_midi_toggle()
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}, False
                if res.get("skipped"):
                    return res, False
                if res.get("ok"):
                    with self._state_lock:
                        self._rodecaster_midi_active = True
                    self._persist_session_flags()
                    return res, True
                if _midi_definitely_not_sent(res):
                    return res, False
                # Ambiguous post-send failure (e.g., helper timed out after MIDISend):
                # treat MIDI as active so STOP sends CC17 instead of recording indefinitely (I1).
                with self._state_lock:
                    self._rodecaster_midi_active = True
                self._persist_session_flags()
                return {**res, "midiUncertain": True}, True

            def _start_obs() -> tuple[dict, bool]:
                res = self._obs_try("StartRecord")
                return res, bool(res.get("ok") and not res.get("skipped"))

            with ThreadPoolExecutor(max_workers=3) as pool:
                fx30_f = pool.submit(_start_fx30)
                midi_f = pool.submit(_start_midi)
                obs_f = pool.submit(_start_obs)
                fx30_start, cameras_started = fx30_f.result()
                midi_res, midi_active = midi_f.result()
                obs_res, obs_started = obs_f.result()

            receipt["fx30"] = fx30_start
            receipt["rodecasterMidi"] = midi_res
            receipt["obs"] = obs_res
            receipt["ok"] = True

            detail = (
                "RECORDING (Just In + CoreAudio + RØDECaster — FX30 skipped)"
                if skip_cameras
                else "RECORDING (FX30 + Just In + CoreAudio + RØDECaster)"
            )
            with self._state_lock:
                self._cameras_started_in_session = cameras_started
                self._rodecaster_midi_active = midi_active
                self._obs_started_in_session = obs_started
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
                    return {
                        "ok": True,
                        "action": "stop",
                        "alreadyStopped": True,
                        **self.status(),
                    }
                if self._state == "arming" and not bridge_was_recording:
                    raise RuntimeError("Cannot STOP while studio ARM is in progress; wait for ARM to finish")
                # Atomically claim RØDECaster MIDI flag AFTER acquiring _op_lock so a duplicate
                # STOP can NEVER send a second CC17 toggle (I1). Keep _cameras_started_in_session
                # True until FX30 /record/stop confirms success so an intermediate persist from
                # _stop_midi() cannot prematurely clear the I2 power-off guard on crash.
                self._rodecaster_midi_active = False
                self._obs_started_in_session = False
                self._set_state("stopping", "stopping", "Stopping recorders and queueing LucidLink delivery…")

            receipt: dict = {"action": "stop", "stoppedAt": _utc_now()}
            try:
                # 1–3 in PARALLEL: RØDECaster MIDI CC17, FX30 /record/stop, optional OBS StopRecord.
                def _stop_midi() -> dict:
                    if not send_midi:
                        return {"ok": True, "skipped": True, "reason": "No active MIDI session"}
                    res = self._send_midi_toggle()
                    # Persist immediately after MIDI completes (without waiting up to 20s for FX30),
                    # collapsing the post-CC17 crash window from ~20s to <1ms (I1).
                    if _midi_definitely_not_sent(res):
                        with self._state_lock:
                            self._rodecaster_midi_active = True
                        res = {**res, "midiStillActive": True}
                    self._persist_session_flags()
                    return res

                def _stop_fx30() -> dict:
                    if not stop_fx30:
                        return {"ok": True, "skipped": True}
                    try:
                        res = _http_json(f"{self.fx30_base_url}/record/stop", method="POST", timeout=20.0)
                    except Exception as exc:
                        res = {"ok": False, "error": str(exc)}
                    if not (isinstance(res, dict) and res.get("ok") is False):
                        with self._state_lock:
                            self._cameras_started_in_session = False
                    self._persist_session_flags()
                    return res

                def _stop_obs() -> dict:
                    if not stop_obs:
                        return {"ok": True, "skipped": True}
                    return self._obs_try("StopRecord")

                with ThreadPoolExecutor(max_workers=3) as pool:
                    midi_f = pool.submit(_stop_midi)
                    fx30_f = pool.submit(_stop_fx30)
                    obs_f = pool.submit(_stop_obs)
                    midi_res = midi_f.result()
                    fx30_res = fx30_f.result()
                    obs_res = obs_f.result()

                # Persist final combined hardware flags after parallel stop dispatch
                # so a crash during V4 stop cannot lose I1/I2 recovery state.
                self._persist_session_flags()

                receipt["rodecasterMidi"] = midi_res
                receipt["fx30"] = fx30_res
                receipt["obs"] = obs_res

                # 4. Stop V4 (Just In Channel1-3 + CoreAudio 4-stem WAV + auto post-record upload)
                # only if V4 itself is recording; retrying STOP for leftover MIDI/FX30 when V4
                # already stopped must not hit a closed Just In instance or corrupt capacity state.
                if bridge_was_recording:
                    v4_stop = (
                        self.bridge.stop_recording(defer_upload=True)
                        if defer_upload
                        else self.bridge.stop_recording()
                    )
                    receipt["v4"] = v4_stop
                    receipt["ok"] = bool(v4_stop.get("ok"))
                else:
                    v4_stop = {"ok": True, "alreadyStopped": True, "skipped": True}
                    receipt["v4"] = v4_stop
                    midi_ok = bool(midi_res.get("ok", True)) if isinstance(midi_res, dict) else True
                    fx30_ok = bool(fx30_res.get("ok", True)) if isinstance(fx30_res, dict) else True
                    receipt["ok"] = midi_ok and fx30_ok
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
                    self._set_state("standby", "standby", detail)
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

    def cams_off(self, *, force_fx30_offline: bool = False) -> dict:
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

            audio_rec = getattr(self.bridge, "audio_backup", None)
            if audio_rec is not None and callable(getattr(audio_rec, "status", None)):
                try:
                    if bool((audio_rec.status() or {}).get("recording")):
                        raise RuntimeError("Shut Down Studio blocked: CoreAudio recording is active")
                except RuntimeError:
                    raise
                except Exception:
                    pass

            try:
                fx30_status = _http_json(f"{self.fx30_base_url}/record/status", method="GET", timeout=5.0)
                if not isinstance(fx30_status, dict) or not isinstance(fx30_status.get("state"), dict):
                    raise ValueError("FX30 bridge returned malformed /record/status payload")
                fx_state = fx30_status["state"]
                if fx_state.get("recording") or fx_state.get("record_action_running") or fx_state.get("ingest_running"):
                    raise RuntimeError("Shut Down Studio blocked: FX30 recording or camera ingest is active")
                # FX30 explicitly confirmed idle; clear any stale cameras-started guard.
                with self._state_lock:
                    self._cameras_started_in_session = False
                self._persist_session_flags()
            except RuntimeError:
                raise
            except Exception as exc:
                # Fail CLOSED on timeouts, HTTP errors, malformed JSON, or active camera session (I2).
                # Only allow proceeding if FX30 bridge is actively refusing connections (genuinely offline)
                # and no FX30 session is active, or caller explicitly passed force_fx30_offline=True.
                if not force_fx30_offline and (cameras_were_started or not _is_connection_refused(exc)):
                    raise RuntimeError(
                        f"Shut Down Studio blocked: FX30 bridge did not confirm idle ({exc})"
                    ) from exc

            # Block shutdown if an active RØDECaster MIDI session is still unstopped (e.g. recovered
            # after crash/restart or after a pre-send MIDI stop failure on a skipCameras session).
            if not force_fx30_offline and self._rodecaster_midi_active:
                raise RuntimeError(
                    "Shut Down Studio blocked: RØDECaster recording session is still active — press STOP first"
                )

            # Quit Just In Mac first (unless post-record is still waiting for final file flush)
            # so it never leaks RAM AND never hangs Kasa's Just In check (I3 & I4).
            post_state = self._post_record_state()
            if post_state != "waiting_for_files":
                just_in_quit = self._quit_just_in(force_after_seconds=5.0, abort_check=self._is_just_in_protected)
                just_in_was_quit = bool(
                    just_in_quit.get("ok")
                    and not just_in_quit.get("deferred")
                    and not just_in_quit.get("alreadyClosed")
                )
            else:
                just_in_quit = {"ok": True, "deferred": True, "reason": "waiting_for_files"}

            kasa_res = self._power_kasa(False)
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
