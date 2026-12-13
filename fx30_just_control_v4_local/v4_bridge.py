#!/usr/bin/env python3
"""Local HTTP bridge for a strict three-channel Just In Mac Lite NDI recording workflow."""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import queue
import signal
import socket
import struct
import subprocess
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.error import URLError
from urllib.request import urlopen
from urllib.parse import parse_qs, urlparse

from audio_backup import AudioBackupRecorder
from email_notifier import EmailNotifier
from ingest import OperationCancelled, copy_verified, create_proxies, is_volume_mounted, movie_files, stable_files, stable_paths
from just_control_api import JustControlApiError, JustControlClient
from recovery import RecoveryAttention, RecoveryWorker, SessionLedger, mapping_from_config, probe_media, utc_now
from delivery import verdict
from retention import prune_verified_local_media
from storage_manager import StorageManager
from snapshots import Snapshot
from studio_orchestrator import StudioOrchestrator
from sync_checker import check_take_sync


DEFAULT_CHANNELS = ["Channel1", "Channel2", "Channel3"]
ACTIVE_POST_STATES = {
    "queued",
    "waiting_for_files",
    "backing_up",
    "copying_masters",
    "creating_proxies",
    "copying_proxies",
    "copying_audio",
    "cancelling",
}
NOTIFICATION_COMMAND = Path("/Users/podcaststudio/Developer/StudioOS-Build-V4/studio_notification.command")
DEFAULT_RECORDING_LOCK = Path("/private/tmp/strict_studio_recording.lock")
DEFAULT_STOP_MARKER = Path("/private/tmp/strict_studio_stop_v4_local.sent")
DEFAULT_NO_CAMERA_RECORD_COMMAND = Path("/Users/podcaststudio/Developer/StudioOS-Build-V4/record_no_camera_v4_local.command")
DEFAULT_NO_CAMERA_STOP_COMMAND = Path("/Users/podcaststudio/Developer/StudioOS-Build-V4/strict_studio_stop_v4_local.command")
DEFAULT_NO_CAMERA_ARM_RECEIPT_DIR = Path("/Users/podcaststudio/Developer/StudioOS-Build-V4/no_camera_test_receipts")
DEFAULT_NO_CAMERA_SESSION = Path("/private/tmp/strict_studio_no_camera_recording.session")


def notify_studio(event_key: str, title: str, message: str, *, enabled: bool = True) -> dict:
    if not enabled:
        return {"ok": True, "sent": False, "disabled": True, "eventKey": event_key}
    try:
        completed = subprocess.run(
            ["/bin/bash", str(NOTIFICATION_COMMAND), event_key, title, str(message)[:500]],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        status = completed.stdout.strip() or "failed"
        return {
            "ok": completed.returncode == 0,
            "sent": status == "sent",
            "status": status,
            "eventKey": event_key,
            **({"error": completed.stderr.strip()} if completed.stderr.strip() else {}),
        }
    except Exception as exc:
        print(f"macOS notification failed for {event_key}: {exc}", flush=True)
        return {"ok": False, "sent": False, "eventKey": event_key, "error": str(exc)}


def notify_request_failure(path: str, error: Exception | str, *, enabled: bool = True) -> None:
    if path == "/v4/record/start":
        notify_studio(
            "record-start-failed",
            "Studio RECORD failed",
            f"Just In did not start all three channels: {error}",
            enabled=enabled,
        )
    elif path == "/v4/record/stop":
        notify_studio(
            "stop-incomplete",
            "Studio STOP incomplete",
            f"Just In did not confirm stop on all channels: {error}",
            enabled=enabled,
        )


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _websocket_send(sock: socket.socket, payload: dict) -> None:
    """Send one client-masked JSON websocket frame; used only for OBS status."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = bytearray([0x81])
    length = len(raw)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.extend([0x80 | 126])
        header.extend(struct.pack("!H", length))
    else:
        header.extend([0x80 | 127])
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    header.extend(bytes(value ^ mask[index % 4] for index, value in enumerate(raw)))
    sock.sendall(header)


def _websocket_receive(sock: socket.socket) -> dict:
    """Read one unfragmented JSON websocket frame from OBS."""
    def read_exact(size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining:
            chunk = sock.recv(remaining)
            if not chunk:
                raise RuntimeError("OBS WebSocket closed while reading record status")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    first, second = read_exact(2)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", read_exact(8))[0]
    masked = bool(second & 0x80)
    mask = read_exact(4) if masked else b""
    raw = read_exact(length)
    if masked:
        raw = bytes(value ^ mask[index % 4] for index, value in enumerate(raw))
    if opcode != 0x1:
        raise RuntimeError("OBS WebSocket returned a non-text record-status frame")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("OBS WebSocket returned invalid record-status JSON") from exc


def obs_request(host: str, port: int, timeout: float, request_type: str, password: str | None = None) -> dict:
    """Send one OBS WebSocket request after a fresh authenticated session."""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
        f"Sec-WebSocket-Key: {key}\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(request)
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(1024)
            if not chunk:
                raise RuntimeError("OBS WebSocket closed during upgrade")
            response.extend(chunk)
            if len(response) > 16384:
                raise RuntimeError("OBS WebSocket upgrade response was too large")
        if not response.startswith(b"HTTP/1.1 101"):
            raise RuntimeError("OBS WebSocket did not accept a read-only status connection")
        hello = _websocket_receive(sock)
        if hello.get("op") != 0:
            raise RuntimeError("OBS WebSocket did not provide its Hello message")
        authentication = (hello.get("d") or {}).get("authentication")
        identify = {"rpcVersion": 1}
        if authentication:
            if not password:
                raise RuntimeError("OBS status requires a configured read-only password")
            salt = str(authentication.get("salt", ""))
            challenge = str(authentication.get("challenge", ""))
            secret = base64.b64encode(hashlib.sha256((password + salt).encode("utf-8")).digest()).decode("ascii")
            identify["authentication"] = base64.b64encode(
                hashlib.sha256((secret + challenge).encode("utf-8")).digest()
            ).decode("ascii")
        _websocket_send(sock, {"op": 1, "d": identify})
        identified = _websocket_receive(sock)
        if identified.get("op") != 2:
            raise RuntimeError("OBS WebSocket did not confirm read-only identification")
        request_id = uuid.uuid4().hex
        _websocket_send(sock, {
            "op": 6,
            "d": {"requestType": request_type, "requestId": request_id},
        })
        result = _websocket_receive(sock)
        data = result.get("d") or {}
        if result.get("op") != 7 or data.get("requestId") != request_id:
            raise RuntimeError(f"OBS did not confirm {request_type}")
        if not (data.get("requestStatus") or {}).get("result"):
            comment = (data.get("requestStatus") or {}).get("comment", "request failed")
            raise RuntimeError(f"OBS {request_type} failed: {comment}")
        return data.get("responseData") or {}


def obs_recording_status(host: str, port: int, timeout: float, password: str | None = None) -> bool:
    """Return OBS's explicit outputActive status without changing OBS state."""
    active = obs_request(host, port, timeout, "GetRecordStatus", password).get("outputActive")
    if active is not True and active is not False:
        raise RuntimeError("OBS did not provide an unambiguous recording status")
    return active


class Bridge:
    def __init__(self, config: dict):
        api_config = config.get("api", {})
        self.config = config
        self.recorder_mode = str(config.get("recorderMode", "just-in")).lower()
        if self.recorder_mode not in {"just-in", "obs"}:
            raise ValueError("recorderMode must be 'just-in' or 'obs'")
        self.api = JustControlClient(
            host=api_config.get("host", "127.0.0.1"),
            port=int(api_config.get("port", 8080)),
            timeout=float(api_config.get("timeoutSeconds", 5)),
        )
        self.channels = config.get("channels") or [{"name": name} for name in DEFAULT_CHANNELS]
        self.source_root = Path(config.get("sourceRoot", str(Path.home() / "Movies" / "JUSTCONTROL_RECORDING")))
        self.backup_root = Path(config["backupRoot"]) if config.get("backupRoot") else None
        self.delivery_root = Path(config.get("deliveryRoot", str(self.source_root)))
        self.proxy_working_root = Path(config.get("proxyWorkingRoot", str(self.source_root.parent / "JUSTCONTROL_PROXIES")))
        self.proxy_delivery_root = Path(config.get("proxyDeliveryRoot", str(self.proxy_working_root)))
        delivery_config = config.get("delivery") or {}
        raw_audio_delivery = config.get("audioDeliveryRoot") or delivery_config.get("rodecasterAudio")
        self.audio_delivery_root = Path(raw_audio_delivery) if raw_audio_delivery else None
        self.extensions = {str(ext).lower() for ext in config.get("extensions", [".mov", ".mp4", ".mxf"])}
        self.proxy_extensions = {str(ext).lower() for ext in config.get("proxyExtensions", [".mov", ".mp4", ".mxf"])}
        bridge_config = config.get("bridge", {})
        self.stable_seconds = float(bridge_config.get("stableSeconds", 3))
        self.settle_timeout_seconds = float(bridge_config.get("settleTimeoutSeconds", 30))
        post_config = config.get("postRecord", {})
        self.auto_post_record = bool(post_config.get("enabled", True))
        self.local_only = bool(post_config.get("localOnly", False))
        self.ffmpeg_path = str(post_config.get("ffmpegPath", "/opt/homebrew/bin/ffmpeg"))
        self.ffprobe_path = str(post_config.get("ffprobePath", "/opt/homebrew/bin/ffprobe"))
        self.proxy_height = int(post_config.get("proxyHeight", 1080))
        self.proxy_video_bitrate = str(post_config.get("proxyVideoBitrate", "10M"))
        self.proxy_audio_bitrate = str(post_config.get("proxyAudioBitrate", "192k"))
        self.proxy_audio_offset_ms = float(post_config.get("proxyAudioOffsetMs", 0.0))
        self.proxy_parallel_workers = max(1, int(post_config.get("proxyParallelWorkers", 3)))
        notification_config = post_config.get("macNotifications") or {}
        self.mac_notifications = bool(notification_config.get("enabled", True))
        self.notify_post_success = bool(notification_config.get("postRecordSuccess", False))
        self.require_all = bool(config.get("requireAllChannels", True))
        obs_config = config.get("obs") or {}
        self.obs_host = str(obs_config.get("host", "127.0.0.1"))
        self.obs_port = int(obs_config.get("port", 4455))
        self.obs_timeout = float(obs_config.get("timeoutSeconds", 5))
        self.obs_password = os.environ.get(str(obs_config.get("passwordEnvironment", "OBS_WEBSOCKET_PASSWORD")))
        self.lock = threading.RLock()
        self.recording = False
        self.session_started_at: float | None = None
        self.sync_check_enabled = bool(config.get("sync_check_enabled", True))
        self.sync_expected_sample_rate = config.get("sync_expected_sample_rate", 48000)
        self.sync_expected_fps = config.get("sync_expected_fps", None)
        self.last_sync_check = None
        self.audio_backup_enabled = bool(config.get("audio_backup_enabled", True))
        self.audio_backup_error = None
        self.audio_backup_result = None
        self.local_take_dir = None
        self.audio_backup = None
        if self.audio_backup_enabled:
            try:
                self.audio_backup = AudioBackupRecorder(
                    device_match=config.get("audio_backup_device_match", "RODECaster Pro II"),
                    split_stems=config.get("audio_backup_split_stems", True),
                    stem_map=config.get("audio_backup_stem_map"),
                    backend=config.get("audio_backup_backend", "coreaudio"),
                    capture_helper=config.get("audio_backup_capture_helper"),
                    buffer_seconds=config.get("audio_backup_buffer_seconds", 16),
                    duration_tolerance_seconds=config.get("audio_backup_duration_tolerance_seconds", 2.0),
                    duration_tolerance_ratio=config.get("audio_backup_duration_tolerance_ratio", 0.01),
                    silence_db=config.get("audio_backup_silence_db", -90),
                    silence_seconds=config.get("audio_backup_silence_seconds", 5),
                    auto_reset_coreaudio=config.get("audio_backup_auto_reset_coreaudio", False),
                )
            except Exception as exc:
                self.audio_backup_error = str(exc)
                print(f"WARNING audio backup initialization failed: {exc}", flush=True)
        self.session_files: list[Path] = []
        self.last_result: dict | None = None
        self.post_status: dict = {"state": "idle"}
        self.post_cancel_event = threading.Event()
        self.post_queue: queue.Queue[dict] = queue.Queue()
        self.post_worker = threading.Thread(target=self._post_worker, name="just-post-record", daemon=True)
        # Capacity evidence must never survive an unobserved bridge restart.
        self.capacity_session_id = uuid.uuid4().hex
        self.storage_manager = StorageManager(config, capacity_session_id=self.capacity_session_id)
        policy = config.get("storagePolicy") or {}
        self.rodecaster_cleanup_command = policy.get("rodecasterCleanupCommand") or [
            "/Users/podcaststudio/Developer/StudioOS-Build-V4/transfer_and_ingest_rodecaster_local.command"
        ]
        self.include_rodecaster_in_completion = bool(policy.get("includeRodecasterInCompletion", True)) and not self.local_only
        self.storage_cleanup_lock = threading.Lock()
        self.recovery_worker = RecoveryWorker(config)
        self.recovery_mapping = mapping_from_config(config) if self.recovery_worker.enabled else []
        self.recovery_ledger: SessionLedger | None = None
        self.liveness_stop = threading.Event()
        self.liveness_thread: threading.Thread | None = None
        try:
            self.recovery_restart_attention = self._recovery_restart_attention()
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self.recovery_restart_attention = f"Unreadable recovery journal. Preserve state. {exc}"
        failed_stop_config = config.get("failedStopRecovery") or {}
        self.recording_lock_path = Path(failed_stop_config.get("recordingLockPath", DEFAULT_RECORDING_LOCK))
        self.stop_marker_path = Path(failed_stop_config.get("stopMarkerPath", DEFAULT_STOP_MARKER))
        no_camera_config = config.get("noCameraRecord") or {}
        self.no_camera_record_command = Path(no_camera_config.get("recordCommand", DEFAULT_NO_CAMERA_RECORD_COMMAND))
        self.no_camera_stop_command = Path(no_camera_config.get("stopCommand", DEFAULT_NO_CAMERA_STOP_COMMAND))
        self.no_camera_arm_receipt_dir = Path(no_camera_config.get("armReceiptDirectory", DEFAULT_NO_CAMERA_ARM_RECEIPT_DIR))
        self.no_camera_session_path = Path(no_camera_config.get("sessionPath", DEFAULT_NO_CAMERA_SESSION))
        self.no_camera_action_lock = threading.Lock()
        self.no_camera_action = {"state": "idle"}
        self.email_notifier = EmailNotifier(config)
        watchdog_config = config.get("recordingWatchdog") or {}
        self.recording_watchdog_enabled = bool(watchdog_config.get("enabled", True))
        self.recording_watchdog_poll_seconds = max(1.0, float(watchdog_config.get("pollSeconds", 5.0)))
        self.recording_watchdog_api_failures_threshold = max(1, int(watchdog_config.get("apiFailureThreshold", 2)))
        self.recording_watchdog_drop_threshold = max(1, int(watchdog_config.get("dropThreshold", 2)))
        self.recording_watchdog_stop = threading.Event()
        self.recording_watchdog_thread: threading.Thread | None = None
        self._watchdog_consecutive_api_errors = 0
        self._watchdog_channel_drop_counts: dict[str, int] = {}
        self._watchdog_alert_sent = False
        self._stopping_recording = False
        self.recording_health: dict = {"ok": True, "state": "idle", "alerts": []}
        retention_config = config.get("retention") or {}
        self.retention_enabled = bool(retention_config.get("enabled", False))
        self.retention_days = float(retention_config.get("retainDays", 14.0))
        self.retention_dry_run = True  # independent remote durability review pending
        self.last_retention: dict | None = None
        try:
            self._restore_jobs()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.writer_protected = True
            self.post_status = {"state": "attention", "error": f"Unreadable delivery journal. Preserve state. {exc}"}
        self.orchestrator = StudioOrchestrator(self, config)
        self.post_worker.start()

    def _persist_runtime_state_required(self, key: str, value: dict) -> None:
        """Persist safety receipts before any local recovery marker is retired."""
        updater = getattr(self.storage_manager, "update_state_key", None)
        if callable(updater):
            updater(key, value)
            return
        state = self.storage_manager._state()
        state[key] = value
        self.storage_manager._write_state(state)

    def _persist_runtime_state(self, key: str, value: dict) -> None:
        try:
            updater = getattr(self.storage_manager, "update_state_key", None)
            if callable(updater):
                updater(key, value)
                return
            state_file = self.storage_manager.state_file
            state = self.storage_manager._state()
            state[key] = value
            state_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = state_file.with_name(f".{state_file.name}.partial-{uuid.uuid4().hex}")
            try:
                temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                temporary.replace(state_file)
            finally:
                temporary.unlink(missing_ok=True)
        except AttributeError:
            # Lightweight unit-test doubles may intentionally omit persistent storage.
            return
        except OSError as exc:
            self.writer_protected = True
            if hasattr(self, "orchestrator"):
                self.orchestrator._write_error = str(exc)
            raise RuntimeError(f"Could not persist {key}: {exc}") from exc

    def _no_camera_action_status(self) -> dict:
        """Return coordinator state only; it is never recorder-state evidence."""
        return dict(getattr(self, "no_camera_action", {"state": "unavailable"}))

    def _fresh_no_camera_arm_receipt(self) -> Path:
        receipt_dir = getattr(self, "no_camera_arm_receipt_dir", DEFAULT_NO_CAMERA_ARM_RECEIPT_DIR)
        receipts = sorted(receipt_dir.glob("*-arm-no-camera.txt"), key=lambda path: path.stat().st_mtime)
        if not receipts:
            raise RuntimeError("ARM: NO CAMERA must pass before a no-camera recording can start")
        receipt = receipts[-1]
        if "result=success mode_restored_on_exit=true" not in receipt.read_text(encoding="utf-8", errors="replace"):
            raise RuntimeError("The latest ARM: NO CAMERA check did not pass")
        if time.time() - receipt.stat().st_mtime > 15 * 60:
            raise RuntimeError("ARM: NO CAMERA is older than 15 minutes; arm again before recording")
        return receipt

    def _start_no_camera_worker(self, action: str, command: Path) -> None:
        """Run the existing guarded shell coordinator, never device controls here."""
        try:
            completed = subprocess.run(
                [str(command)],
                cwd="/Users/podcaststudio/Developer/StudioOS-Build-V4",
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            output = (completed.stdout + "\n" + completed.stderr).strip()[-2000:]
            with self.no_camera_action_lock:
                if completed.returncode == 0:
                    self.no_camera_action = {
                        "state": "sent" if action == "start" else "stop-sent",
                        "action": action,
                        "finishedAt": utc_now(),
                        "detail": output or ("No-camera command completed"),
                    }
                else:
                    self.no_camera_action = {
                        "state": "attention",
                        "action": action,
                        "finishedAt": utc_now(),
                        "detail": output or "The guarded no-camera command did not complete",
                    }
        except (OSError, subprocess.TimeoutExpired) as exc:
            with self.no_camera_action_lock:
                self.no_camera_action = {"state": "attention", "action": action, "finishedAt": utc_now(), "detail": str(exc)}

    def _launch_no_camera_worker(self, action: str, command: Path) -> dict:
        with self.no_camera_action_lock:
            current = self._no_camera_action_status()
            if current.get("state") in {"starting", "stopping"}:
                raise RuntimeError("A no-camera recorder request is already in progress")
            self.no_camera_action = {
                "state": "starting" if action == "start" else "stopping",
                "action": action,
                "requestedAt": utc_now(),
            }
        # Start after releasing the state lock. This preserves the short
        # single-flight check and lets an immediate test worker publish its
        # completion without waiting on the request thread.
        threading.Thread(
            target=self._start_no_camera_worker,
            args=(action, command),
            name=f"no-camera-{action}",
            daemon=True,
        ).start()
        return {
            "ok": True,
            "action": f"no-camera-{action}",
            "accepted": True,
            "detail": "The existing guarded no-camera coordinator is running. This is not recording or media proof.",
        }

    def _use_orchestrator_for_no_camera(self) -> bool:
        orch = getattr(self, "orchestrator", None)
        if orch is None:
            return False
        # Legacy paths point to retired receipts and must never select a shell fallback.
        return True

    def arm_no_camera_recording(self, *, synchronous: bool = False) -> dict:
        orch = getattr(self, "orchestrator", None)
        if orch is None:
            raise RuntimeError("StudioOrchestrator is unavailable for no-camera ARM")
        return orch.arm(skip_cameras=True, synchronous=synchronous)

    def acknowledge_no_camera_attention(self) -> dict:
        if self.recording:
            raise RuntimeError("No-camera attention cannot be acknowledged while recording")
        with self.no_camera_action_lock:
            previous = dict(self.no_camera_action)
            self.no_camera_action = {"state": "idle", "acknowledgedAt": utc_now()}
        return {"ok": True, "action": "no-camera-acknowledge", "previous": previous}

    def start_no_camera_recording(self) -> dict:
        """Launch no-camera recording via StudioOrchestrator or legacy guarded script."""
        if self.recording:
            raise RuntimeError("V4 already reports a recording; no-camera RECORD was not sent")
        if self.post_status.get("state") in ACTIVE_POST_STATES:
            raise RuntimeError("No-camera RECORD is blocked while V4 post-record work is active")
        if self._use_orchestrator_for_no_camera():
            with self.no_camera_action_lock:
                if self._no_camera_action_status().get("state") in {"starting", "stopping"}:
                    raise RuntimeError("A no-camera recorder request is already in progress")
                self.no_camera_action = {"state": "starting", "action": "start", "requestedAt": utc_now()}
            try:
                receipt = self.orchestrator.record(skip_cameras=True)
            except Exception as exc:
                with self.no_camera_action_lock:
                    self.no_camera_action = {
                        "state": "attention",
                        "action": "start",
                        "finishedAt": utc_now(),
                        "detail": str(exc),
                    }
                raise
            with self.no_camera_action_lock:
                self.no_camera_action = {
                    "state": "sent" if receipt.get("ok") else "attention",
                    "action": "start",
                    "finishedAt": utc_now(),
                    "detail": "No-camera recording started via StudioOrchestrator",
                }
            return {
                "ok": receipt.get("ok") is True,
                "error": receipt.get("error"),
                "action": "no-camera-start",
                "accepted": True,
                "skipCameras": True,
                "orchestrator": receipt,
            }
        command = getattr(self, "no_camera_record_command", DEFAULT_NO_CAMERA_RECORD_COMMAND)
        if not command.is_file() or not os.access(command, os.X_OK):
            raise RuntimeError("The guarded no-camera record coordinator is unavailable")
        session_path = getattr(self, "no_camera_session_path", DEFAULT_NO_CAMERA_SESSION)
        if session_path.exists():
            raise RuntimeError("A no-camera recording session already needs STOP verification")
        receipt = self._fresh_no_camera_arm_receipt()
        result = self._launch_no_camera_worker("start", command)
        result["armReceipt"] = str(receipt)
        return result

    def stop_no_camera_recording(self) -> dict:
        """Stop no-camera recording via StudioOrchestrator or legacy guarded script, never retrying a toggle."""
        if self._use_orchestrator_for_no_camera():
            if (
                not self.recording
                and not getattr(self.orchestrator, "_rodecaster_midi_active", False)
                and not getattr(self.orchestrator, "_obs_started_in_session", False)
            ):
                raise RuntimeError("V4 does not report an active recording; no-camera STOP was not sent")
            with self.no_camera_action_lock:
                if self._no_camera_action_status().get("state") in {"starting", "stopping"}:
                    raise RuntimeError("A no-camera recorder request is already in progress")
                self.no_camera_action = {"state": "stopping", "action": "stop", "requestedAt": utc_now()}
            try:
                receipt = self.orchestrator.stop()
            except Exception as exc:
                with self.no_camera_action_lock:
                    self.no_camera_action = {
                        "state": "attention",
                        "action": "stop",
                        "finishedAt": utc_now(),
                        "detail": str(exc),
                    }
                raise
            with self.no_camera_action_lock:
                self.no_camera_action = {
                    "state": "stop-sent" if receipt.get("ok") else "attention",
                    "action": "stop",
                    "finishedAt": utc_now(),
                    "detail": "No-camera recording stopped via StudioOrchestrator",
                }
            return {
                "ok": receipt.get("ok") is True,
                "error": receipt.get("error"),
                "action": "no-camera-stop",
                "accepted": True,
                "orchestrator": receipt,
            }
        if not self.recording:
            raise RuntimeError("V4 does not report an active recording; no-camera STOP was not sent")
        command = getattr(self, "no_camera_stop_command", DEFAULT_NO_CAMERA_STOP_COMMAND)
        if not command.is_file() or not os.access(command, os.X_OK):
            raise RuntimeError("The guarded no-camera STOP coordinator is unavailable")
        session_path = getattr(self, "no_camera_session_path", DEFAULT_NO_CAMERA_SESSION)
        if not session_path.exists():
            # If the post-start receipt write failed, the coordinator leaves
            # explicit mode + the normal guarded recording lock in place. That
            # is enough evidence to send the same one-shot no-camera STOP,
            # and avoids stranding a live recorder behind a missing receipt.
            try:
                mode = self.storage_manager.mode_file.read_text(encoding="utf-8").strip()
            except (AttributeError, OSError):
                mode = ""
            recording_lock = getattr(self, "recording_lock_path", DEFAULT_RECORDING_LOCK)
            orch = getattr(self, "orchestrator", None)
            orch_no_camera_active = bool(
                orch is not None
                and getattr(orch, "_skip_cameras_active", False)
                and (getattr(orch, "_state", None) == "recording" or self.recording)
            )
            if not orch_no_camera_active and (mode != "ndi-test" or not recording_lock.exists()):
                raise RuntimeError("No-camera STOP is blocked because its guarded session marker is missing")
        return self._launch_no_camera_worker("stop", command)

    def _failed_stop_recovery_mode(self) -> tuple[str, bool]:
        try:
            mode = self.storage_manager.mode_file.read_text(encoding="utf-8").strip() or "strict"
        except (OSError, AttributeError):
            mode = "strict"
        return mode, mode != "ndi-test"

    def _failed_stop_recovery_just_in(self) -> tuple[dict[str, dict], bool]:
        """Require each requested channel to explicitly return rec=false."""
        observed: dict[str, dict] = {}
        try:
            configured = set(self.api.all_channels())
        except JustControlApiError as exc:
            return {name: {"state": "unknown", "error": str(exc)} for name in self.requested_names}, False
        all_stopped = True
        for name in self.requested_names:
            if name not in configured:
                observed[name] = {"state": "unknown", "error": "Requested channel is not configured"}
                all_stopped = False
                continue
            try:
                response = self.api.recording_status(name)
                recording = response.get("rec") if isinstance(response, dict) else None
                if recording is False:
                    observed[name] = {"state": "stopped", "recording": False}
                elif recording is True:
                    observed[name] = {"state": "recording", "recording": True}
                    all_stopped = False
                else:
                    observed[name] = {"state": "unknown", "error": "Just In did not provide rec=true or rec=false"}
                    all_stopped = False
            except JustControlApiError as exc:
                observed[name] = {"state": "unknown", "error": str(exc)}
                all_stopped = False
        return observed, all_stopped

    def _failed_stop_recovery_obs(self) -> dict:
        recovery_config = getattr(self, "config", {}).get("failedStopRecovery") or {}
        obs_config = recovery_config.get("obs") or {}
        password = None
        password_env = str(obs_config.get("passwordEnvironment", "OBS_WEBSOCKET_PASSWORD")).strip()
        if password_env:
            password = os.environ.get(password_env)
        try:
            recording = obs_recording_status(
                str(obs_config.get("host", "127.0.0.1")),
                int(obs_config.get("port", 4455)),
                float(obs_config.get("timeoutSeconds", 3)),
                password,
            )
            return {"state": "recording" if recording else "stopped", "recording": recording}
        except (OSError, RuntimeError, ValueError) as exc:
            return {"state": "unknown", "error": str(exc)}

    def _failed_stop_recovery_fx30(self) -> dict:
        try:
            with urlopen(self.storage_manager.fx30_status_url, timeout=3) as response:
                payload = json.load(response)
            state = payload.get("state") if isinstance(payload, dict) else None
            recording = state.get("recording") if isinstance(state, dict) else None
            action_running = state.get("record_action_running") if isinstance(state, dict) else None
            if recording is False and action_running is False:
                return {"state": "stopped", "recording": False, "recordActionRunning": False}
            if recording is True or action_running is True:
                return {"state": "recording", "recording": recording, "recordActionRunning": action_running}
            return {"state": "unknown", "error": "FX30 bridge did not provide explicit inactive recording state"}
        except (OSError, URLError, ValueError, json.JSONDecodeError) as exc:
            return {"state": "unknown", "error": str(exc)}

    def failed_stop_recovery_status(
        self,
        *,
        just_in_snapshot: tuple[dict[str, dict], bool] | None = None,
    ) -> dict:
        """Read-only eligibility for recovering V4's stale in-memory STOP state."""
        if just_in_snapshot is not None:
            just_in, just_in_stopped = just_in_snapshot
        else:
            just_in, just_in_stopped = self._failed_stop_recovery_just_in()
        mode, cameras_required = self._failed_stop_recovery_mode()
        stale_state = bool(self.recording or getattr(self, "session_started_at", None) is not None)
        active_post = self.post_status.get("state") in ACTIVE_POST_STATES
        if not stale_state:
            reason = "V4 does not retain a recording or session flag"
        elif active_post:
            reason = "V4 is still performing post-record work"
        elif not just_in_stopped:
            reason = "Every requested Just In channel must explicitly report stopped"
        else:
            reason = "Ready for physical RØDECaster confirmation and final read-only checks"
        receipt = (self.storage_manager._state().get("failedStopRecovery") or {}).copy()
        return {
            "eligible": stale_state and not active_post and just_in_stopped,
            "reason": reason,
            "staleV4Session": stale_state,
            "postRecordActive": active_post,
            "justIn": just_in,
            "mode": mode,
            "camerasRequired": cameras_required,
            "receipt": receipt or None,
        }

    def _retire_failed_stop_markers(self) -> list[str]:
        failures = []
        retired: list[tuple[Path, bool]] = []
        for marker in (self.recording_lock_path, self.stop_marker_path):
            try:
                if marker.is_dir():
                    marker.rmdir()
                    retired.append((marker, True))
                else:
                    existed = marker.exists()
                    marker.unlink(missing_ok=True)
                    if existed:
                        retired.append((marker, False))
            except OSError as exc:
                failures.append(f"{marker}: {exc}")
                # Do not leave one guard cleared if the paired marker could
                # not be retired. These markers are intentionally empty.
                for previous, was_directory in reversed(retired):
                    try:
                        if was_directory:
                            previous.mkdir(exist_ok=True)
                        else:
                            previous.touch(exist_ok=True)
                    except OSError as restore_error:
                        failures.append(f"could not restore {previous}: {restore_error}")
                break
        return failures

    def recover_failed_stop(self, rodecaster_confirmed_off: bool, confirmation_source: str) -> dict:
        """Clear only a proven stale V4 state. It never sends a recorder command."""
        with self.lock:
            persisted = self.storage_manager._state()
            prior_receipt = (persisted.get("failedStopRecovery") or {}).copy()
            stale_state = bool(self.recording or getattr(self, "session_started_at", None) is not None)
            if prior_receipt.get("result") == "recovered" and not stale_state:
                return {"ok": True, "action": "recover-failed-stop", "alreadyRecovered": True, "receipt": prior_receipt}
            if not stale_state:
                raise RuntimeError("Failed STOP recovery is available only while V4 retains a recording or session flag")
            if self.post_status.get("state") in ACTIVE_POST_STATES:
                raise RuntimeError("Failed STOP recovery is blocked while V4 post-record work is active")

            just_in, just_in_stopped = self._failed_stop_recovery_just_in()
            if not just_in_stopped:
                raise RuntimeError("Failed STOP recovery is blocked: every requested Just In channel must explicitly report stopped")
            obs = self._failed_stop_recovery_obs()
            if obs.get("state") != "stopped":
                raise RuntimeError("Failed STOP recovery is blocked: OBS recording inactive was not positively confirmed")
            mode, cameras_required = self._failed_stop_recovery_mode()
            fx30 = {"state": "not-required"}
            if cameras_required:
                fx30 = self._failed_stop_recovery_fx30()
                if fx30.get("state") != "stopped":
                    raise RuntimeError("Failed STOP recovery is blocked: FX30 recording inactive was not positively confirmed")
            if rodecaster_confirmed_off is not True:
                raise RuntimeError("Failed STOP recovery requires explicit confirmation that the physical RØDECaster REC light and timer are off")
            if not confirmation_source.strip():
                raise RuntimeError("Failed STOP recovery requires a physical RØDECaster confirmation source")

            receipt = {
                "action": "recover-failed-stop",
                "validatedAt": utc_now(),
                "previousSession": {
                    "recording": self.recording,
                    "sessionStartedAt": self.session_started_at,
                    "lastResult": self.last_result,
                },
                "originalStopFailure": persisted.get("failedStop") or {
                    "state": "not-persisted",
                    "detail": "The stale session predates durable failed-STOP receipts.",
                },
                "observedStoppedStates": {"justIn": just_in, "obs": obs, "fx30": fx30, "mode": mode},
                "rodecasterConfirmation": {
                    "confirmedOff": True,
                    "source": confirmation_source.strip(),
                    "confirmedAt": utc_now(),
                },
                "result": "validated",
            }
            # This receipt is durable before any marker can be removed.
            self._persist_runtime_state_required("failedStopRecovery", receipt)
            marker_failures = self._retire_failed_stop_markers()
            if marker_failures:
                receipt.update({"result": "marker-retirement-failed", "markerErrors": marker_failures, "finishedAt": utc_now()})
                self._persist_runtime_state_required("failedStopRecovery", receipt)
                raise RuntimeError("Failed STOP recovery is blocked because safety markers could not be retired")

            self.recording = False
            self.session_started_at = None
            receipt.update({"result": "recovered", "recoveredAt": utc_now(), "retiredMarkers": [str(self.recording_lock_path), str(self.stop_marker_path)]})
            self._persist_runtime_state_required("failedStopRecovery", receipt)
            self.last_result = {"ok": True, "action": "recover-failed-stop", "recoveredAt": receipt["recoveredAt"]}
            return {"ok": True, "action": "recover-failed-stop", "alreadyRecovered": False, "receipt": receipt}

    def _post_record_summary(self) -> dict:
        persisted = self.storage_manager._state()
        verification = persisted.get("postRecordVerification") or {}
        cleanup = persisted.get("rodecasterCleanup") or {"state": "idle"}
        post_state = verification.get("state", "idle")
        cleanup_state = cleanup.get("state", "idle")
        active_post = post_state == "running" or self.post_status.get("state") in ACTIVE_POST_STATES
        include_rode = getattr(self, "include_rodecaster_in_completion", True)
        active_cleanup = include_rode and cleanup_state in {"checking", "copying", "verifying", "cleaning"}
        checks = [
            {
                "key": "recording-stopped",
                "label": "Recording stopped and files finalised",
                "passed": not self.recording and post_state in {"complete", "attention", "failed"},
            },
            {
                "key": "local-masters",
                "label": "SSD masters finalised",
                "passed": bool(verification.get("mastersVerified")),
                "count": verification.get("masterCount"),
            },
            {
                "key": "local-proxies",
                "label": "SSD proxies created and media-verified",
                "passed": bool(verification.get("proxiesVerified")),
                "count": verification.get("proxyCount"),
            },
        ]
        if include_rode:
            checks.append({
                "key": "rodecaster",
                "label": "RØDECaster archived and card cleanup checked",
                "passed": cleanup_state == "complete",
            })
        all_passed = (post_state == "complete" and verification.get("ok") is True
                      and verification.get("audioVerified") is True
                      and all(item["passed"] for item in checks))
        if self.recording:
            state = "recording"
            headline = "RECORDING IN PROGRESS"
            detail = "Post-record verification starts after STOP + DELIVER."
        elif active_post or active_cleanup:
            state = "running"
            headline = "POST-RECORD CHECKS RUNNING"
            detail = "Keep the studio and storage connected while files are copied and verified."
        elif all_passed:
            state = "complete"
            headline = "LOCAL RECORDING VERIFIED"
            detail = "Masters and playable proxies are finalised and delivered to LucidLink."
        elif include_rode and post_state == "complete" and cleanup_state == "attention":
            state = "attention"
            headline = "VIDEO DELIVERY PASSED — RØDECASTER NEEDS ATTENTION"
            detail = cleanup.get("error") or "The RØDECaster archive or cleanup check did not complete."
        elif post_state in {"attention", "failed", "cancelled"} or (include_rode and cleanup_state == "attention"):
            state = "attention"
            headline = "POST-RECORD CHECKS NEED ATTENTION"
            detail = verification.get("error") or cleanup.get("error") or "One or more delivery checks did not pass."
        elif include_rode and post_state == "complete":
            state = "attention"
            headline = "VIDEO VERIFIED — RØDECASTER CHECK PENDING"
            detail = "Local masters and proxies passed; RØDECaster has not yet completed its archive check."
        else:
            state = "pending"
            headline = "NO COMPLETED POST-RECORD CHECK YET"
            detail = "Run STOP after recording to finalise masters and create local SSD proxies."
        return {
            "state": state,
            "headline": headline,
            "detail": detail,
            "allChecksPassed": all_passed,
            "completedAt": verification.get("completedAt"),
            "jobId": verification.get("jobId"),
            "proxyTiming": verification.get("proxyTiming"),
            "checks": checks,
            "rodecasterIncluded": include_rode,
            "rodecaster": cleanup,
        }

    @property
    def requested_names(self) -> list[str]:
        return [str(channel["name"]) for channel in self.channels if channel.get("enabled", True)]

    def _recovery_restart_attention(self) -> str | None:
        """A persisted non-terminal recovery manifest is never silently resumed."""
        state = self.storage_manager._state().get("recoverySession") or {}
        path = state.get("path")
        if not path:
            return None
        try:
            ledger = SessionLedger.load(Path(path))
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            return f"Recovery session state cannot be read after restart: {exc}"
        if ledger.manifest.get("state") not in {"editor_ready", "attention", "complete"}:
            return "Recovery session was interrupted by a bridge restart; inspect its manifest before another take."
        return None

    def _persist_recovery_session(self) -> None:
        if getattr(self, "recovery_ledger", None) is None:
            return
        self._persist_runtime_state("recoverySession", {
            "sessionId": self.recovery_ledger.session_id,
            "path": str(self.recovery_ledger.path),
            "state": self.recovery_ledger.manifest.get("state"),
            "updatedAt": utc_now(),
        })

    def _begin_recovery_session(self) -> None:
        if not getattr(self, "recovery_worker", None) or not self.recovery_worker.enabled:
            return
        self.recovery_ledger = SessionLedger(self.recovery_worker.staging_root / "SESSIONS", self.recovery_mapping)
        self._persist_recovery_session()

    def _observe_liveness_once(self) -> None:
        """Read recorder and source-file evidence only. It never controls a recorder."""
        ledger = getattr(self, "recovery_ledger", None)
        if ledger is None or not self.recording:
            return
        recovery_config = self.config.get("recovery") or {}
        now = time.time()
        warning_after = float(recovery_config.get("noGrowthWarningSeconds", 10))
        failure_after = float(recovery_config.get("noGrowthFailureSeconds", 30))
        suspected: list[str] = []
        for mapping in self.recovery_mapping:
            channel = mapping["justInChannel"]
            evidence: dict = {"observedAt": utc_now(), "channel": channel}
            try:
                evidence["recording"] = bool(self.api.recording_status(channel).get("rec"))
            except JustControlApiError as exc:
                evidence["recording"] = None
                evidence["recordingError"] = str(exc)
            try:
                paths = self.api.recording_paths(channel).get("paths") or []
            except JustControlApiError as exc:
                paths = []
                evidence["pathsError"] = str(exc)
            normalized = []
            for item in paths:
                raw = item.get("path") if isinstance(item, dict) else item
                if raw:
                    normalized.append(str(raw))
            evidence["paths"] = normalized
            previous = (ledger.manifest.get("liveness") or {}).get(channel) or {}
            observed_files = []
            for raw in normalized:
                path = Path(raw)
                if path.is_file():
                    stat = path.stat()
                    observed_files.append({"path": str(path), "sizeBytes": stat.st_size, "modifiedAt": stat.st_mtime})
            evidence["files"] = observed_files
            previous_sizes = {item.get("path"): item.get("sizeBytes") for item in previous.get("files") or []}
            grew = any(item["sizeBytes"] > (previous_sizes.get(item["path"]) or 0) for item in observed_files)
            last_growth = now if grew else float(previous.get("lastGrowthAt") or now)
            evidence["lastGrowthAt"] = last_growth
            idle_seconds = max(0.0, now - last_growth)
            evidence["noGrowthSeconds"] = round(idle_seconds, 1)
            evidence["warning"] = bool(observed_files and idle_seconds >= warning_after)
            evidence["suspectedFailed"] = bool(
                evidence.get("recording") is False
                or (observed_files and idle_seconds >= failure_after and evidence.get("recording") is not True)
                or (evidence.get("recording") is False and not normalized)
            )
            ledger.manifest.setdefault("liveness", {})[channel] = evidence
            if evidence["suspectedFailed"]:
                suspected.append(channel)
        if suspected:
            ledger.transition("recording_suspect")
            ledger.emit("ndi.failure_suspected", {"channels": suspected})
        else:
            ledger.persist()

    def _liveness_loop(self) -> None:
        interval = max(1.0, float((self.config.get("recovery") or {}).get("livenessPollSeconds", 10)))
        while not self.liveness_stop.wait(interval):
            try:
                self._observe_liveness_once()
            except Exception as exc:
                if getattr(self, "recovery_ledger", None) is not None:
                    self.recovery_ledger.manifest.setdefault("livenessErrors", []).append({"at": utc_now(), "error": str(exc)})
                    self.recovery_ledger.persist()

    def _start_liveness_monitor(self) -> None:
        if getattr(self, "recovery_ledger", None) is None:
            return
        self.liveness_stop.clear()
        self._observe_liveness_once()
        self.liveness_thread = threading.Thread(target=self._liveness_loop, name="v4-recovery-liveness", daemon=True)
        self.liveness_thread.start()

    def _stop_liveness_monitor(self) -> None:
        if not hasattr(self, "liveness_stop"):
            return
        self.liveness_stop.set()
        if self.liveness_thread is not None:
            self.liveness_thread.join(timeout=2)
        self.liveness_thread = None

    def _recording_health_status(self) -> dict:
        health = getattr(self, "recording_health", None)
        if not isinstance(health, dict):
            return {"ok": True, "state": "idle", "alerts": []}
        return {**health, "alerts": list(health.get("alerts") or [])}

    def _check_recording_health_once(self) -> dict:
        """Verify live Just In channels and CoreAudio backup stay active mid-take."""
        if not self.recording or getattr(self, "_stopping_recording", False):
            if (getattr(self, "recording_health", {}) or {}).get("state") != "alert":
                self.recording_health = {"ok": True, "state": "idle", "alerts": []}
            return self._recording_health_status()

        take = getattr(self, "take_id", None)
        alerts: list[str] = []
        channel_states: dict[str, str] = {}
        api_failed = False
        drop_counts = getattr(self, "_watchdog_channel_drop_counts", None)
        if not isinstance(drop_counts, dict):
            drop_counts = {}
            self._watchdog_channel_drop_counts = drop_counts
        drop_threshold = max(1, int(getattr(self, "recording_watchdog_drop_threshold", 2)))

        if self.recorder_mode != "obs":
            for name in self.requested_names:
                is_recording = None
                try:
                    rec_status = self.api.recording_status(name)
                    if bool(rec_status.get("rec")):
                        is_recording = True
                    else:
                        is_recording = False
                except JustControlApiError as exc:
                    api_failed = True
                    channel_states[name] = f"unreachable: {exc}"

                if is_recording is False and hasattr(self.api, "recording_paths"):
                    try:
                        if bool((self.api.recording_paths(name) or {}).get("paths")):
                            is_recording = True
                    except JustControlApiError:
                        pass

                if is_recording is True:
                    drop_counts[name] = 0
                    channel_states[name] = "recording"
                elif is_recording is False:
                    drop_counts[name] = drop_counts.get(name, 0) + 1
                    channel_states[name] = "stopped"
                    if drop_counts[name] >= drop_threshold:
                        alerts.append(f"Just In {name} stopped recording unexpectedly")

            if api_failed:
                self._watchdog_consecutive_api_errors = getattr(self, "_watchdog_consecutive_api_errors", 0) + 1
                threshold = getattr(self, "recording_watchdog_api_failures_threshold", 2)
                if self._watchdog_consecutive_api_errors >= threshold:
                    alerts.append(
                        f"Just In Mac Lite NDI stopped answering during recording ({self._watchdog_consecutive_api_errors} consecutive checks)"
                    )
            else:
                self._watchdog_consecutive_api_errors = 0

        if not self.recording or getattr(self, "_stopping_recording", False) or take != getattr(self, "take_id", None):
            return self._recording_health_status()

        recorder = getattr(self, "audio_backup", None)
        if recorder is not None and not getattr(self, "audio_backup_start_error", None):
            try:
                audio_state = recorder.status()
                if audio_state.get("process_crashed"):
                    alerts.append("CoreAudio RØDECaster backup process crashed mid-take")
                elif not audio_state.get("recording"):
                    alerts.append("CoreAudio RØDECaster backup stopped unexpectedly mid-take")
                if int(audio_state.get("dropped_frames") or 0) > 0:
                    alerts.append(
                        f"CoreAudio backup reported {int(audio_state['dropped_frames'])} dropped frames"
                    )
            except Exception as exc:
                alerts.append(f"CoreAudio backup health check failed: {exc}")

        if not self.recording or getattr(self, "_stopping_recording", False) or take != getattr(self, "take_id", None):
            return self._recording_health_status()
        now_iso = utc_now()
        previous = getattr(self, "recording_health", {}) or {}
        if alerts:
            detected_at = previous.get("detectedAt") if previous.get("state") == "alert" else now_iso
            self.recording_health = {
                "ok": False,
                "state": "alert",
                "alerts": alerts,
                "channels": channel_states,
                "checkedAt": now_iso,
                "detectedAt": detected_at,
                "backupNote": "Sony FX30 SD cards and RØDECaster microSD remain independent hardware backups.",
            }
            if not getattr(self, "_watchdog_alert_sent", False):
                self._watchdog_alert_sent = True
                summary_text = "; ".join(alerts)
                print(f"URGENT RECORDING WATCHDOG ALERT: {summary_text}", flush=True)
                notify_studio(
                    f"recording-watchdog-{int(self.session_started_at or time.time())}",
                    "URGENT: Studio recording interrupted!",
                    summary_text,
                    enabled=getattr(self, "mac_notifications", True),
                )
                notifier = getattr(self, "email_notifier", None)
                if notifier is not None:
                    notifier.notify_alert(
                        "recording-mid-take-drop",
                        "StudioOS URGENT: Recording interrupted mid-take",
                        alerts, job_id=getattr(self, "take_id", None),
                    )
        else:
            self.recording_health = {
                "ok": True,
                "state": "healthy",
                "alerts": [],
                "channels": channel_states,
                "checkedAt": now_iso,
            }
        return dict(self.recording_health)

    def _recording_watchdog_loop(self) -> None:
        interval = max(1.0, float(getattr(self, "recording_watchdog_poll_seconds", 5.0)))
        stop_event = self.recording_watchdog_stop
        while not stop_event.wait(interval):
            if not self.recording:
                break
            try:
                self._check_recording_health_once()
            except Exception as exc:
                print(f"WARNING recording watchdog poll error: {exc}", flush=True)

    def _start_recording_watchdog(self) -> None:
        if not getattr(self, "recording_watchdog_enabled", True):
            return
        self.recording_watchdog_stop = threading.Event()
        self._stopping_recording = False
        self._watchdog_consecutive_api_errors = 0
        self._watchdog_channel_drop_counts = {}
        self._watchdog_alert_sent = False
        self.recording_health = {"ok": True, "state": "healthy", "alerts": [], "checkedAt": utc_now()}
        self.recording_watchdog_thread = threading.Thread(
            target=self._recording_watchdog_loop,
            name="v4-recording-watchdog",
            daemon=True,
        )
        self.recording_watchdog_thread.start()

    def _stop_recording_watchdog(self) -> None:
        self._stopping_recording = True
        stop_event = getattr(self, "recording_watchdog_stop", None)
        if stop_event is not None:
            stop_event.set()
        thread = getattr(self, "recording_watchdog_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        self.recording_watchdog_thread = None
        if (getattr(self, "recording_health", {}) or {}).get("state") == "healthy":
            self.recording_health = {"ok": True, "state": "idle", "alerts": []}

    def prune_local_media(self, *, dry_run: bool | None = None, retain_days: float | None = None) -> dict:
        with self.lock:
            if self.recording:
                raise RuntimeError("Local media pruning is unavailable while recording")
            if self.post_status.get("state") in ACTIVE_POST_STATES:
                raise RuntimeError("Local media pruning is unavailable while post-record processing is active")
        effective_dry_run = True
        state = self.storage_manager._state()
        protected = list(getattr(self, "session_files", []))
        for owner in [state.get("postRecordVerification") or {}, state.get("recoverySession") or {},
                      *(state.get("deliveryJobs") or {}).values()]:
            if owner.get("state") != "complete":
                protected.extend(owner.get("files") or [])
                protected.append(owner.get("local_take_dir"))
                if owner and not owner.get("files") and owner.get("state") not in {"idle", "start_failed"}:
                    protected.append(self.source_root)
        effective_days = getattr(self, "retention_days", 14.0) if retain_days is None else float(retain_days)
        if self.local_only:
            return {
                "ok": False,
                "dryRun": effective_dry_run,
                "error": "Refusing to prune local media when V4 is running in localOnly mode",
            }
        result = prune_verified_local_media(
            self.source_root,
            self.delivery_root,
            audio_delivery_root=getattr(self, "audio_delivery_root", None),
            extensions=self.proxy_extensions,
            retain_days=effective_days,
            dry_run=effective_dry_run, protected_paths=protected,
        )
        self.last_retention = result
        return result

    def _post_readiness(self) -> dict:
        source_mounted = self.source_root.is_dir() and is_volume_mounted(self.source_root)
        source_files_readable = False
        if source_mounted:
            try:
                with os.scandir(self.source_root) as entries:
                    next(entries, None)
                source_files_readable = True
            except OSError:
                source_files_readable = False
        checks = {
            "sourceRoot": source_mounted,
            "sourceFilesReadable": source_files_readable,
            "backupVolume": self.backup_root is None or (self.backup_root.parent.is_dir() and is_volume_mounted(self.backup_root)),
            "proxyWorkingParent": self.proxy_working_root.parent.is_dir() and is_volume_mounted(self.proxy_working_root),
            "ffmpeg": Path(self.ffmpeg_path).is_file(),
            "ffprobe": Path(self.ffprobe_path).is_file(),
        }
        if not self.local_only:
            checks["deliveryVolume"] = self.delivery_root.parent.is_dir() and is_volume_mounted(self.delivery_root)
            checks["proxyDeliveryVolume"] = self.proxy_delivery_root.parent.is_dir() and is_volume_mounted(self.proxy_delivery_root)
            audio_delivery_root = getattr(self, "audio_delivery_root", None)
            if audio_delivery_root is not None:
                checks["audioDeliveryVolume"] = audio_delivery_root.parent.is_dir() and is_volume_mounted(audio_delivery_root)
        return {"ok": all(checks.values()), "checks": checks}

    def _channel_details(self, name: str, all_channels: set[str], active_channels: set[str]) -> dict:
        detail = {"name": name, "configured": name in all_channels, "active": name in active_channels}
        if name not in all_channels:
            detail["error"] = "Channel is not configured in Just In Mac Lite NDI"
            return detail
        try:
            detail["canRecord"] = self.api.can_record(name).get("rec") is True
        except JustControlApiError as exc:
            detail["error"] = str(exc)
            return detail
        warnings = []
        try:
            rec_response = self.api.recording_status(name)
            rec_raw = rec_response.get("rec") if isinstance(rec_response, dict) else None
            if isinstance(rec_raw, bool):
                detail["recording"] = rec_raw
            else:
                detail["recording"] = None
                warnings.append("Just In did not provide rec=true or rec=false")
        except JustControlApiError as exc:
            detail["recording"] = None
            warnings.append(f"Recording status unavailable: {exc}")
        try:
            detail["filename"] = self.api.current_filename(name).get("value", "")
        except JustControlApiError as exc:
            detail["filename"] = ""
            warnings.append(f"Current filename unavailable: {exc}")
        if warnings:
            detail["warnings"] = warnings
        return detail

    def _obs_status(self) -> dict:
        try:
            data = obs_request(self.obs_host, self.obs_port, self.obs_timeout, "GetRecordStatus", self.obs_password)
            return {"reachable": True, "recording": data.get("outputActive"), "outputPath": data.get("outputPath")}
        except Exception as exc:
            return {"reachable": False, "error": str(exc)}

    def _audio_backup_status(self) -> dict:
        recorder = getattr(self, "audio_backup", None)
        status = {"enabled": getattr(self, "audio_backup_enabled", False),
                  "backend": "coreaudio",
                  "recording": False, "device_found": False, "file_path": None, "stem_files": {},
                  "silence_alert": False, "silence_events_count": 0, "dropped_frames": 0,
                  "last_error": getattr(self, "audio_backup_error", None)}
        if recorder is not None:
            status.update(recorder.status())
            if getattr(self, "audio_backup_error", None):
                status["last_error"] = self.audio_backup_error
        return status

    def audio_levels(self, *, auto_monitor: bool = False) -> dict:
        recorder = getattr(self, "audio_backup", None)
        if recorder is None:
            return {
                "enabled": False,
                "recording": False,
                "monitoring": False,
                "mode": "disabled",
                "backend": None,
                "device_found": False,
                "device_name": None,
                "elapsed_sec": 0.0,
                "bytes": 0,
                "main_mix_bytes": 0,
                "dropped_frames": 0,
                "silence_alert": False,
                "process_crashed": False,
                "last_error": getattr(self, "audio_backup_error", None),
                "stale": True,
                "meters": [],
            }
        payload = recorder.live_levels(auto_monitor=auto_monitor)
        payload["enabled"] = bool(getattr(self, "audio_backup_enabled", True))
        if getattr(self, "audio_backup_error", None) and not payload.get("last_error"):
            payload["last_error"] = self.audio_backup_error
        return payload

    def set_audio_monitor(self, enabled: bool) -> dict:
        recorder = getattr(self, "audio_backup", None)
        if recorder is None:
            return {"ok": False, "monitoring": False, "error": "Audio backup is disabled"}
        if enabled:
            started = recorder.start_monitor()
            return {"ok": True, "monitoring": bool(started)}
        recorder.stop_monitor()
        return {"ok": True, "monitoring": False}

    def _prepare_audio_backup(self) -> bool:
        recorder = getattr(self, "audio_backup", None)
        if recorder is None:
            return False
        try:
            return recorder.detect_device() is not None
        except Exception as exc:
            self.audio_backup_error = str(exc)
            print(f"WARNING audio device detection failed: {exc}", flush=True)
            return False

    def _start_audio_backup(self) -> None:
        self.audio_backup_result = None
        self.audio_backup_start_error = None
        recorder = getattr(self, "audio_backup", None)
        if recorder is None:
            return
        self.audio_backup_error = None
        try:
            self.local_take_dir = self.source_root / "TAKES" / (
                datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
            )
            if not recorder.start(self.local_take_dir):
                raise RuntimeError(recorder.last_error or "Audio backup did not start")
        except Exception as exc:
            self.audio_backup_error = str(exc)
            self.audio_backup_start_error = str(exc)
            if self.recorder_mode == "just-in":
                raise RuntimeError(f"Required audio capture failed: {exc}") from exc

    def _stop_audio_backup(self) -> dict | None:
        if getattr(self, "audio_backup_result", None) is not None:
            return self.audio_backup_result
        recorder = getattr(self, "audio_backup", None)
        if recorder is None:
            return None
        try:
            result = recorder.stop()
        except Exception as exc:
            result = {"ok": False, "file_path": recorder.file_path,
                      "bytes": 0, "stem_files": {}, "silence_events": [], "error": str(exc)}
        if getattr(self, "audio_backup_start_error", None):
            # Cleanup may return a previous take's cached receipt after a
            # rejected restart. Never attribute that file to this take.
            result = {"ok": False, "file_path": None, "bytes": 0,
                      "stem_files": {}, "silence_events": [], "error": self.audio_backup_start_error}
        self.audio_backup_result = result
        if result.get("error"):
            self.audio_backup_error = result["error"]
            print(f"WARNING audio backup stop: {result['error']}", flush=True)
        self._persist_runtime_state("audioBackup", result)
        return result

    def status(self) -> dict:
        cache = self.__dict__.setdefault("_snapshots", Snapshot())
        payload, meta = cache.read(self._collect_status)
        payload.update(meta, recording=self.recording, postRecord=dict(self.post_status),
                       writerProtected=getattr(self, "writer_protected", False))
        payload["requestedChannels"] = self.requested_names
        if getattr(self, "orchestrator", None):
            payload["studioOrchestrator"] = self.orchestrator.status()
        if meta["stale"] or any(item["stale"] for item in payload.get("sources", {}).values()):
            payload.update(stale=True, ok=False, apiReachable=False, channels=[],
                           error=meta["refreshError"] or "Status stale. Waiting for fresh evidence.",
                           postRecordReadiness={"ok": False, "checks": {}},
                           storageReport={"ok": False, "surfaces": [], "status": "stale"})
        return payload

    def _collect_status(self, *, authorize=False) -> dict:
        sources = {}
        def read(name, probe, deadline):
            if authorize:
                return probe()
            cache = self.__dict__.setdefault("_snapshot_" + name, Snapshot())
            data, sources[name] = cache.read(probe, deadline=deadline)
            return data
        storage_report = read("storage", self.storage_manager.report, 3)
        payload = {
            "ok": False,
            "service": "fx30-just-control-v4-local",
            "audio_backup": self._audio_backup_status(),
            "last_sync_check": getattr(self, "last_sync_check", None),
            "recorderMode": self.recorder_mode,
            "localOnly": self.local_only,
            "api": {"baseUrl": getattr(self.api, "base_url", "unavailable")},
            "sourceRoot": str(self.source_root),
            "sourceMounted": self.source_root.exists() and is_volume_mounted(self.source_root),
            "backupRoot": str(self.backup_root) if self.backup_root else None,
            "backupMounted": (self.backup_root.parent.exists() and is_volume_mounted(self.backup_root)) if self.backup_root else False,
            "deliveryRoot": str(self.delivery_root),
            "deliveryMounted": self.delivery_root.parent.exists() and is_volume_mounted(self.delivery_root),
            "proxyWorkingRoot": str(self.proxy_working_root),
            "proxyDeliveryRoot": str(self.proxy_delivery_root),
            "delivery": dict(getattr(self, "config", {}).get("delivery") or {
                "provider": "local-only" if self.local_only else "configured delivery",
                "justInMasters": str(self.delivery_root),
                "justInProxies": str(self.proxy_delivery_root),
            }),
            "postRecord": dict(self.post_status),
            "postRecordReadiness": read("mounts", self._post_readiness, 2),
            "requestedChannels": self.requested_names,
            "recording": self.recording,
            "recordingHealth": self._recording_health_status(),
            "email": self.email_notifier.status() if getattr(self, "email_notifier", None) else {"enabled": False},
            "writerProtected": getattr(self, "writer_protected", False),
            "pendingJobs": {k: j["state"] for k, j in getattr(self, "delivery_jobs", {}).items() if j["state"] != "complete"},
            "lastRetention": getattr(self, "last_retention", None),
            "studioOrchestrator": self.orchestrator.status() if getattr(self, "orchestrator", None) else {"enabled": False, "state": "standby"},
            "lastResult": self.last_result,
            "storageReport": storage_report, "sources": sources,
            "rodecasterCleanup": (self.storage_manager._state().get("rodecasterCleanup") or {"state": "idle"}),
            "postRecordSummary": self._post_record_summary(),
            "failedStopRecovery": None,
            "noCameraRecord": self._no_camera_action_status(),
            "recovery": {
                "enabled": bool(getattr(self, "recovery_worker", None) and self.recovery_worker.enabled),
                "localTestOnly": bool(getattr(self, "recovery_worker", None) and self.recovery_worker.local_test_only),
                "session": dict(self.recovery_ledger.manifest) if getattr(self, "recovery_ledger", None) else None,
                "restartAttention": getattr(self, "recovery_restart_attention", None),
                "zowiePrerequisite": (getattr(self, "config", {}).get("recovery") or {}).get("zowiePrerequisite") or {},
            },
        }
        if self.recorder_mode == "obs":
            payload["failedStopRecovery"] = self.failed_stop_recovery_status()
            obs = self._obs_status()
            payload["obs"] = obs
            payload["apiReachable"] = True
            payload["activeChannels"] = []
            payload["allChannels"] = []
            payload["channels"] = []
            payload["ok"] = bool(obs.get("reachable")) and bool(payload["postRecordReadiness"].get("ok"))
            return payload
        try:
            all_channels = set(self.api.all_channels())
            active_channels = set(self.api.active_channels())
            payload["apiReachable"] = True
            payload["allChannels"] = sorted(all_channels)
            payload["activeChannels"] = sorted(active_channels)
            payload["missingRequestedChannels"] = [name for name in self.requested_names if name not in all_channels]
            names = self.requested_names
            if len(names) > 1:
                with ThreadPoolExecutor(max_workers=min(3, len(names))) as pool:
                    channels_list = list(pool.map(lambda n: self._channel_details(n, all_channels, active_channels), names))
            else:
                channels_list = [self._channel_details(name, all_channels, active_channels) for name in names]
            payload["channels"] = channels_list
            payload["ok"] = storage_report.get("ok") is True and payload["postRecordReadiness"].get("ok") is True and not payload["missingRequestedChannels"] and all(
                item.get("canRecord") for item in payload["channels"]
            )
            # Derive failedStopRecovery Just In snapshot from the exact channel poll above
            # instead of issuing 4 redundant sequential HTTP requests to :8080.
            observed: dict[str, dict] = {}
            all_stopped = True
            for detail in channels_list:
                cname = detail["name"]
                if not detail.get("configured"):
                    observed[cname] = {"state": "unknown", "error": "Requested channel is not configured"}
                    all_stopped = False
                elif detail.get("recording") is False:
                    observed[cname] = {"state": "stopped", "recording": False}
                elif detail.get("recording") is True:
                    observed[cname] = {"state": "recording", "recording": True}
                    all_stopped = False
                else:
                    observed[cname] = {"state": "unknown", "error": detail.get("error") or "Just In did not provide rec=true or rec=false"}
                    all_stopped = False
            payload["failedStopRecovery"] = self.failed_stop_recovery_status(just_in_snapshot=(observed, all_stopped))
        except JustControlApiError as exc:
            payload["apiReachable"] = False
            payload["error"] = str(exc)
            observed = {name: {"state": "unknown", "error": str(exc)} for name in self.requested_names}
            payload["failedStopRecovery"] = self.failed_stop_recovery_status(just_in_snapshot=(observed, False))
        return payload

    def discover(self):
        return self.prepare(discovery=True)

    def prepare(self, *, discovery=False) -> dict:
        if getattr(self, "recovery_restart_attention", None):
            raise RuntimeError(self.recovery_restart_attention)
        usb_detected = self._prepare_audio_backup()
        current = self._collect_status(authorize=True) if hasattr(self, "config") else self.status()
        if self.recorder_mode == "obs":
            if not (current.get("obs") or {}).get("reachable"):
                raise RuntimeError("OBS WebSocket is unavailable")
            return {"preparedRecorder": "obs", "rodecaster_usb_detected": usb_detected}
        storage = current.get("storageReport") or {}
        if not usb_detected:
            raise RuntimeError("RØDECaster USB missing. Check physical power and reconnect.")
        capacity_required = False
        if hasattr(self.storage_manager, "rodecaster_capacity"):
            capacity = self.storage_manager.rodecaster_capacity()
            capacity_required = capacity.get("state") != "confirmed" or capacity.get("gateOpen") is not True
            if not discovery and capacity_required:
                raise RuntimeError("Confirm current remaining RØDECaster card minutes")
        if not storage.get("ok") and not (discovery and set(storage.get("hardFailures", [])) == {"rodecaster-capacity"}):
            raise RuntimeError(
                "Required storage is unavailable: " + ", ".join(storage.get("hardFailures") or ["unknown storage"])
            )
        readiness = current.get("postRecordReadiness", {})
        if self.auto_post_record and not readiness.get("ok"):
            failed = [name for name, ready in readiness.get("checks", {}).items() if not ready]
            raise RuntimeError(f"Post-record workflow is not ready: {', '.join(failed)}")
        if hasattr(self, "config") and not discovery:
            for surface in storage.get("surfaces", []):
                if surface.get("required") and "freeBytes" in surface and surface.get("status") != "ready":
                    raise RuntimeError(f"Insufficient recording headroom on {surface.get('key')}")
            channels = current.get("channels", [])
            if len(channels) != 3 or not all(c.get("recording") is False and c.get("canRecord") is True
                                              for c in channels):
                raise RuntimeError("Confirm all three Just In channels are idle and can record")
        missing = current.get("missingRequestedChannels", [])
        if missing and self.require_all:
            raise RuntimeError(f"Missing requested Just In Mac Lite NDI channels: {', '.join(missing)}")
        prepared = []
        for channel in self.channels:
            name = str(channel["name"])
            if name not in current.get("allChannels", []):
                continue
            if name not in current.get("activeChannels", []):
                self.api.start_channel(name)
            capture = channel.get("capturePreset")
            if capture:
                self.api.load_capture_preset(name, capture, channel.get("capturePresetId"))
            destination = channel.get("destinationPreset")
            if destination:
                self.api.load_destination_preset(name, destination, channel.get("destinationPresetId"))
            prepared.append(name)
        if len(set(prepared)) != 3 or len(prepared) != 3:
            raise RuntimeError("Exactly three enabled Just In channels are required")
        return {"preparedChannels": prepared, "rodecaster_usb_detected": usb_detected,
                "capacityRequired": capacity_required}

    def storage_report(self, *, refresh_sony: bool = False) -> dict:
        return self.storage_manager.report(refresh_sony=refresh_sony)

    def confirm_rodecaster_capacity(self, remaining_minutes: float, source: str) -> dict:
        return {"ok": True, "action": "confirm-rodecaster-capacity", "capacity": self.storage_manager.confirm_rodecaster_capacity(remaining_minutes, source)}

    def override_rodecaster_capacity(self, phrase: str, reason: str) -> dict:
        return {"ok": True, "action": "override-rodecaster-capacity", "capacity": self.storage_manager.override_rodecaster_capacity(phrase, reason)}

    def recover_rodecaster_capacity(self) -> dict:
        return {"ok": True, "action": "recover-rodecaster-capacity", "capacity": self.storage_manager.recover_rodecaster_capacity()}

    def start_rodecaster_cleanup(self) -> dict:
        if self.recording:
            raise RuntimeError("RØDECaster Mac archive is unavailable while recording")
        if self.post_status.get("state") in ACTIVE_POST_STATES:
            raise RuntimeError("RØDECaster Mac archive is unavailable while local post-record work is active")
        if not self.storage_cleanup_lock.acquire(blocking=False):
            raise RuntimeError("RØDECaster storage cleanup is already running")
        self.storage_manager.state_file.parent.mkdir(parents=True, exist_ok=True)

        def worker() -> None:
            try:
                subprocess.run(
                    [str(item) for item in self.rodecaster_cleanup_command],
                    cwd="/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge",
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=3600,
                )
            except Exception as exc:
                self._persist_runtime_state(
                    "rodecasterCleanup",
                    {
                        "state": "attention",
                        "updatedAt": datetime.now().isoformat(timespec="seconds"),
                        "error": str(exc),
                    },
                )
            finally:
                self.storage_cleanup_lock.release()

        threading.Thread(target=worker, name="rodecaster-storage-clean", daemon=True).start()
        return {"ok": True, "action": "rodecaster-clean", "state": "checking"}

    def open_delivered_files(self, target: str = "all") -> dict:
        paths = {
            "masters": self.delivery_root,
            "proxies": self.proxy_delivery_root,
            "rodecaster": Path("/Users/podcaststudio/Documents/RODECASTER_AUDIO"),
        }
        selected = list(paths.items()) if target == "all" else [(target, paths.get(target))]
        if not selected or selected[0][1] is None:
            raise ValueError("Unknown delivered-files target")
        opened = []
        missing = []
        for name, path in selected:
            if path and path.is_dir() and is_volume_mounted(path):
                subprocess.run(["/usr/bin/open", str(path)], check=False, timeout=10)
                opened.append({"target": name, "path": str(path)})
            else:
                missing.append({"target": name, "path": str(path) if path else None})
        if not opened:
            raise RuntimeError("No verified delivery folders are currently available")
        return {"ok": True, "action": "open-delivered-files", "opened": opened, "missing": missing}

    def _recording_started(self, name: str, attempts: int = 10, delay: float = 0.25) -> bool:
        for attempt in range(attempts):
            try:
                if self.api.recording_status(name).get("rec") is True:
                    return True
            except JustControlApiError:
                pass
            try:
                if self.api.recording_paths(name).get("paths"):
                    return True
            except JustControlApiError:
                pass
            if attempt + 1 < attempts:
                time.sleep(delay)
        return False

    def _recording_stopped(self, name: str, attempts: int = 10, delay: float = 0.25) -> Optional[bool]:
        """Return True/False when the live API provides evidence, otherwise None."""
        for attempt in range(attempts):
            evidence = None
            try:
                rec = self.api.recording_status(name).get("rec")
                paths = self.api.recording_paths(name).get("paths")
                if type(rec) is bool and isinstance(paths, list):
                    if rec is False and not paths:
                        return True
                    evidence = False
            except (JustControlApiError, AttributeError):
                pass
            if attempt + 1 < attempts:
                time.sleep(delay)
        return evidence

    def start_recording(self, proposed_filename: str = "") -> dict:
        if getattr(self, "orchestrator", None):
            return self.orchestrator.direct(True, proposed_filename=proposed_filename)
        return self._start_recording(proposed_filename)

    def _start_recording(self, proposed_filename: str = "") -> dict:
        with self.lock:
            if self.recording:
                raise RuntimeError("A v4 local recording is already active")
            if self.post_status.get("state") in ACTIVE_POST_STATES:
                raise RuntimeError(
                    f"Previous take is still in post-record processing ({self.post_status.get('state')}). "
                    "Wait for /v4/status postRecord.state=complete before starting another recording."
                )
            if getattr(self, "writer_protected", False) or self.post_status.get("state") == "deferred":
                raise RuntimeError("Writer closure unresolved")
            self.prepare()
            if self.recorder_mode == "obs":
                self._start_audio_backup()
                try:
                    obs_request(self.obs_host, self.obs_port, self.obs_timeout, "StartRecord", self.obs_password)
                    if not obs_recording_status(self.obs_host, self.obs_port, self.obs_timeout, self.obs_password):
                        raise RuntimeError("OBS accepted StartRecord but recording could not be verified")
                except Exception:
                    self._stop_audio_backup()
                    raise
                self.recording = True
                self.session_started_at = time.time()
                self.session_files = []
                result = {"ok": True, "action": "start", "recorder": "obs", "startedAt": datetime.now().isoformat(timespec="seconds")}
                self.last_result = result
                return result
            self.take_id = getattr(getattr(self, "orchestrator", None), "_take_id", None) or uuid.uuid4().hex
            self.take_manifest = tuple(self.requested_names)
            self.channel_paths = {}
            if hasattr(self, "delivery_jobs"):
                self.existing = list(map(str, movie_files(self.source_root, self.extensions)))
                self._save_job({"id": self.take_id, "manifest": list(self.take_manifest),
                                "sessionStartedAt": time.time(), "existing": self.existing}, "starting")
            self._begin_recovery_session()
            # Start audio backup before cameras so CoreAudio USB spin-up never
            # clips the opening seconds of a take. A failed start blocks all channels.
            try:
                if getattr(self, "audio_backup_enabled", False) and self.audio_backup is None:
                    raise RuntimeError("Required CoreAudio capture is unavailable")
                self._start_audio_backup()
                if hasattr(self, "config"):
                    if self.audio_backup is None or self.audio_backup.status().get("recording") is not True:
                        self._stop_audio_backup()
                        raise RuntimeError("CoreAudio did not enter recording state")
            except Exception:
                if hasattr(self, "delivery_jobs") and (not self.audio_backup or self.audio_backup.status().get("recording") is False):
                    self._save_job({**self.delivery_jobs[self.take_id], "closed": True}, "start_failed")
                raise
            # Verify Channel 1 starts first (fail-fast without touching other channels if
            # Just In is rejecting starts), then start remaining channels in parallel.
            names = list(self.requested_names)
            started: list[str] = []
            attempted: list[str] = []

            def _start_one_channel(name: str) -> str:
                try:
                    self.api.start_recording(name, proposed_filename)
                except JustControlApiError:
                    if not self._recording_started(name):
                        raise
                else:
                    if not self._recording_started(name):
                        raise RuntimeError(
                            f"Just In Mac Lite NDI accepted the start request for {name}, "
                            "but no active recording could be verified"
                        )
                return name

            try:
                if names:
                    first = names[0]
                    attempted.append(first)
                    started.append(_start_one_channel(first))
                rest = names[1:]
                if len(rest) > 1:
                    attempted.extend(rest)
                    with ThreadPoolExecutor(max_workers=min(3, len(rest))) as pool:
                        futures = [(n, pool.submit(_start_one_channel, n)) for n in rest]
                        first_exc: Exception | None = None
                        for _n, fut in futures:
                            try:
                                started.append(fut.result())
                            except Exception as exc:
                                if first_exc is None:
                                    first_exc = exc
                        if first_exc is not None:
                            raise first_exc
                else:
                    for name in rest:
                        attempted.append(name)
                        started.append(_start_one_channel(name))
            except Exception:
                for name in attempted:
                    try:
                        self.api.stop_recording(name)
                    except Exception:
                        pass
                self._stop_audio_backup()
                if hasattr(self, "delivery_jobs"):
                    self.recording = True  # retain control until explicit STOP and full writer reconciliation
                    self.session_started_at = self.delivery_jobs[self.take_id]["sessionStartedAt"]
                    self._save_job(self.delivery_jobs[self.take_id], "stop_unknown")
                # A partial/failed start can still have consumed unknown device time.
                self.storage_manager.mark_rodecaster_take_attention(
                    "Recording start did not complete and take duration is unknown; reconfirm capacity"
                )
                if getattr(self, "recovery_ledger", None) is not None:
                    self.recovery_ledger.transition("attention", startFailureAt=utc_now())
                    self.recovery_ledger.emit("recording.start_failed", {"attemptedChannels": attempted})
                    self._persist_recovery_session()
                raise
            self.recording = True
            self.session_started_at = time.time()
            self.session_files = []
            if getattr(self, "recovery_ledger", None) is not None:
                self.recovery_ledger.transition("recording", verifiedStartAt=utc_now(), startedChannels=started)
                self.recovery_ledger.emit("recording.start_verified", {"channels": started})
                self._persist_recovery_session()
                self._start_liveness_monitor()
            if hasattr(self, "delivery_jobs"):
                self._save_job({**self.delivery_jobs[self.take_id], "sessionStartedAt": self.session_started_at,
                                "local_take_dir": str(self.local_take_dir)}, "recording")
            self._start_recording_watchdog()
            # An explicit amber override is bounded to one successful start.
            self.storage_manager.consume_rodecaster_override()
            result = {"ok": True, "action": "start", "channels": started, "startedAt": datetime.now().isoformat(timespec="seconds")}
            self.last_result = result
            return result

    def stop_recording(self, *, defer_upload: bool = False) -> dict:
        if getattr(self, "orchestrator", None):
            return self.orchestrator.direct(False, defer_upload=defer_upload)
        return self._stop_recording(defer_upload=defer_upload)

    def _stop_recording(self, *, defer_upload: bool = False) -> dict:
        with self.lock:
            session_started_at = self.session_started_at
            was_recording = self.recording or session_started_at is not None
            if self.recorder_mode == "obs":
                try:
                    if was_recording:
                        obs_request(self.obs_host, self.obs_port, self.obs_timeout, "StopRecord", self.obs_password)
                    if obs_recording_status(self.obs_host, self.obs_port, self.obs_timeout, self.obs_password):
                        raise RuntimeError("OBS stop was accepted but recording is still active")
                    stopped_at = time.time()
                finally:
                    audio_result = self._stop_audio_backup() if was_recording else getattr(self, "audio_backup_result", None)
                self.recording = False
                self.session_started_at = None
                self.session_files = []
                result = {"ok": True, "audio_backup": audio_result, "action": "stop", "recorder": "obs", "alreadyStopped": not was_recording, "stoppedAt": datetime.now().isoformat(timespec="seconds")}
                if defer_upload:
                    result["uploadDeferred"] = True
                elif self.auto_post_record and was_recording:
                    result["postRecord"] = self._queue_post_record(session_started_at, stopped_at)
                self.last_result = result
                return result
            if was_recording and hasattr(self, "delivery_jobs"):
                try:
                    self._save_job(self.delivery_jobs[self.take_id], "stop_unknown")
                except RuntimeError:
                    # The previous active writer record remains durable. Still stop local channels.
                    self.writer_protected = True
            self._stop_liveness_monitor()
            self._stop_recording_watchdog()
            stopped = []
            errors = {}
            session_files = list(getattr(self, "session_files", []))
            def _stop_one_channel(name: str) -> tuple[str, list[Path], str | None]:
                ch_files: list[Path] = []
                request_error = None
                try:
                    for item in self.api.recording_paths(name).get("paths") or []:
                        raw_path = item.get("path") if isinstance(item, dict) else item
                        if raw_path:
                            ch_files.append(Path(str(raw_path)))
                except JustControlApiError:
                    pass
                try:
                    self.api.stop_recording(name)
                except JustControlApiError as exc:
                    request_error = exc
                stop_state = self._recording_stopped(name)
                if stop_state is True:
                    return name, ch_files, None
                if request_error is not None:
                    return name, ch_files, str(request_error)
                if stop_state is None:
                    return name, ch_files, "stop request returned, but Just In did not provide terminal status"
                return name, ch_files, "stop request returned but the channel still reports recording"

            try:
                names = list(self.requested_names)
                if len(names) > 1:
                    with ThreadPoolExecutor(max_workers=min(3, len(names))) as pool:
                        stop_results = list(pool.map(_stop_one_channel, names))
                else:
                    stop_results = [_stop_one_channel(name) for name in names]
                for name, ch_files, err_msg in stop_results:
                    if hasattr(self, "channel_paths"):
                        self.channel_paths[name] = list(map(str, ch_files))
                    session_files.extend(ch_files)
                    if err_msg is None:
                        stopped.append(name)
                    else:
                        errors[name] = err_msg
                stopped_at = time.time()
            finally:
                audio_result = self._stop_audio_backup() if was_recording else getattr(self, "audio_backup_result", None)
            if errors:
                self.storage_manager.mark_rodecaster_take_attention(
                    "Not every recorder stop was verified; take duration is unknown; reconfirm capacity"
                )
                if getattr(self, "recovery_ledger", None) is not None:
                    self.recovery_ledger.transition("stop_unknown", stopErrors=errors)
                    self.recovery_ledger.emit("recording.stop_unknown", {"errors": errors})
                    self._persist_recovery_session()
                failure = {
                    "action": "stop",
                    "audio_backup": audio_result,
                    "failedAt": utc_now(),
                    "previousSession": {"recording": self.recording, "sessionStartedAt": session_started_at},
                    "stoppedChannels": stopped,
                    "channelErrors": errors,
                }
                self._persist_runtime_state("failedStop", failure)
                self.last_result = {"ok": False, **failure}
                raise RuntimeError(
                    "Failed to stop every requested channel: "
                    + "; ".join(f"{name}: {message}" for name, message in errors.items())
                )
            capacity = None
            if was_recording and session_started_at is not None:
                capacity = self.storage_manager.mark_rodecaster_take_complete(session_started_at, stopped_at)
            self.recording = False
            self.session_started_at = None
            self.session_files = []
            if getattr(self, "recovery_ledger", None) is not None:
                self.recovery_ledger.transition("settling", verifiedStopAt=utc_now(), stoppedChannels=stopped)
                self.recovery_ledger.emit("recording.stop_terminal", {"channels": stopped})
                self._persist_recovery_session()
            result = {
                "ok": True,
                "action": "stop",
                "channels": stopped,
                "audio_backup": audio_result,
                "alreadyStopped": not was_recording,
                "stoppedAt": datetime.now().isoformat(timespec="seconds"),
            }
            if capacity is not None:
                result["rodecasterCapacity"] = capacity
            if defer_upload:
                result["uploadDeferred"] = True
            if (self.auto_post_record or hasattr(self, "delivery_jobs")) and stopped and was_recording:
                result["postRecord"] = self._queue_post_record(
                    session_started_at, stopped_at, session_files=session_files,
                    defer_upload=defer_upload or not self.auto_post_record
                )
            self.last_result = result
            return result

    def _restore_jobs(self):
        self.writer_protected = False
        self.job_lock = threading.RLock()
        state = self.storage_manager._state()
        self.delivery_jobs = state.get("deliveryJobs", {})
        old = state.get("postRecordVerification", {})
        if old.get("state") in ACTIVE_POST_STATES | {"running", "stop_unknown", "deferred"} and old.get("jobId") not in self.delivery_jobs:
            self.writer_protected = True
            self.post_status = {"state": "attention", "error": "Legacy pending writer. Reconcile files before continuing."}
            return
        for raw in list(self.delivery_jobs.values()):
            if raw["state"] in {"complete", "start_failed"}:
                continue
            self.writer_protected |= not raw.get("closed", False)
            self.post_status = {"state": raw["state"], "jobId": raw["id"]}
            if raw["state"] in {"recording", "starting", "stop_unknown"}:
                self.recording = True
                self.session_started_at = raw["sessionStartedAt"]
                self.take_id = raw["id"]
                self.take_manifest = raw["manifest"]
                self.channel_paths = raw.get("channelPaths", {})
                self.existing = raw.get("existing", [])
                self.local_take_dir = raw.get("local_take_dir")
                self.post_status.update(state="stop_unknown", error="Interrupted take. Check recorders and use STOP.")
            elif raw["state"] in ACTIVE_POST_STATES:
                self._enqueue_saved(raw)

    def _save_job(self, job, phase, verification=None):
        if not hasattr(self, "delivery_jobs"):
            return
        with self.job_lock:
            updated = {**job, "files": list(map(str, job.get("files", []))), "state": phase}
            previous = self.delivery_jobs.get(job["id"], {})
            if previous.get("state") == "cancelled" and self.post_cancel_event.is_set():
                updated["state"] = "cancelled"
                if phase == "complete":
                    raise OperationCancelled("Cancelled before terminal commit")
            jobs = {**self.delivery_jobs, job["id"]: updated}
            try:
                if verification is None:
                    self._persist_runtime_state_required("deliveryJobs", jobs)
                else:
                    updated["verification"] = verification
                    self.storage_manager.commit_delivery(jobs, verification)
            except Exception as exc:
                self.writer_protected = True
                self.orchestrator._write_error = f"Delivery state write failed: {exc}"
                raise RuntimeError(self.orchestrator._write_error) from exc
            self.delivery_jobs = jobs
            self.writer_protected = any(not j.get("closed") for j in jobs.values())

    def _enqueue_saved(self, raw):
        job = {**raw, "files": [Path(p) for p in raw["files"]]}
        self.post_cancel_event.clear()
        self._save_job(job, "queued")
        self.post_status = {"state": "queued", "jobId": job["id"]}
        self.post_queue.put(job)
        return {"ok": True, **self.post_status}

    def _settle_writers(self, job):
        from delivery import match_channels
        from ingest import identity, no_links
        deadline = time.monotonic() + self.settle_timeout_seconds
        original = job.get("identities")
        while True:
            if self.post_cancel_event.is_set():
                raise OperationCancelled("Cancelled before writer closure")
            paths = list(job["files"])
            if len(paths) < 3:
                paths += [p for p in movie_files(self.source_root, self.extensions)
                          if str(p) not in job.get("existing", []) and p not in paths
                          and p.stat().st_mtime >= job["sessionStartedAt"]]
            if (len(paths) == 3 and all(p.is_relative_to(self.source_root) and no_links(p)
                    and not p.is_relative_to(self.source_root / "TAKES") and p.is_file()
                    and str(p) not in job.get("existing", []) and p.stat().st_mtime >= job["notBefore"]
                    for p in paths) and match_channels(paths, job)):
                before = [identity(p) for p in paths]
                if original and original != before:
                    raise RuntimeError("Source identity changed after finalization")
                if self.post_cancel_event.wait(self.stable_seconds):
                    raise OperationCancelled("Cancelled while settling")
                if (before == [identity(p) for p in paths] and all(row[2] > 0 for row in before)
                        and self.audio_backup is not None and self.audio_backup.status().get("recording") is False
                        and job.get("stopConfirmed") is True):
                    job.update(closed=True, files=paths, identities=before)
                    phase = "deferred" if job.get("deferred") else "creating_proxies"
                    self._save_job(job, phase)
                    self.post_status = {**self.post_status, "state": phase}
                    return paths
            if time.monotonic() >= deadline:
                raise RuntimeError("Expected writer closure or take attribution unresolved")
            self.post_cancel_event.wait(.1)

    def _queue_post_record(
        self,
        session_started_at: float | None,
        stopped_at: float | None = None,
        *,
        session_files: list[Path] | None = None,
        defer_upload: bool = False,
    ) -> dict:
        not_before = (session_started_at or (time.time() - 86400)) - 10
        files = list(dict.fromkeys(session_files or []))
        if not files and not hasattr(self, "delivery_jobs"):
            files = [item for item in movie_files(self.source_root, self.extensions) if item.stat().st_mtime >= not_before]
        job_id = getattr(self, "take_id", None) or uuid.uuid4().hex
        job = {
            "id": job_id,
            "files": files,
            "manifest": list(getattr(self, "take_manifest", DEFAULT_CHANNELS)),
            "channelPaths": getattr(self, "channel_paths", {}),
            "deferred": defer_upload, "stopConfirmed": True,
            "partial": getattr(getattr(self, "orchestrator", None), "_partial", False),
            "existing": getattr(self, "existing", []),
            "notBefore": not_before,
            "sessionStartedAt": session_started_at,
            "sessionStoppedAt": stopped_at,
            "audio_backup": getattr(self, "audio_backup_result", None),
            "local_take_dir": str(getattr(self, "local_take_dir", None) or
                                  self.source_root / "TAKES" / f"{job_id}-{uuid.uuid4().hex[:8]}"),
            "recoveryPath": str(self.recovery_ledger.path) if getattr(self, "recovery_ledger", None) else None,
        }
        self._save_job(job, "queued")
        self.post_cancel_event.clear()
        self.post_status = {
            "state": "queued",
            "jobId": job_id,
            "audio_backup": job.get("audio_backup"),
            "local_take_dir": job.get("local_take_dir"),
            "filesFound": len(files),
            "queuedAt": datetime.now().isoformat(timespec="seconds"),
        }
        self._persist_runtime_state("postRecordVerification", {
            "state": "running",
            "jobId": job_id,
            "audio_backup": job.get("audio_backup"),
            "local_take_dir": job.get("local_take_dir"),
            "startedAt": datetime.now().isoformat(timespec="seconds"),
            "mastersVerified": False,
            "proxiesVerified": False,
        })
        self.post_queue.put(job)
        return dict(self.post_status)

    def _post_worker(self) -> None:
        while True:
            job = self.post_queue.get()
            try:
                self._process_post_job(job)
            except OperationCancelled as exc:
                self.post_status = {
                    "state": "cancelled",
                    "jobId": job["id"],
                    "audio_backup": job.get("audio_backup"),
                    "local_take_dir": job.get("local_take_dir"),
                    "error": str(exc),
                    "cancelledAt": datetime.now().isoformat(timespec="seconds"),
                }
                self.last_result = {"ok": False, "action": "post-record-cancel", **self.post_status}
                self._persist_runtime_state("postRecordVerification", {
                    "state": "cancelled",
                    "jobId": job["id"],
                    "audio_backup": job.get("audio_backup"),
                    "local_take_dir": job.get("local_take_dir"),
                    "error": str(exc),
                    "updatedAt": datetime.now().isoformat(timespec="seconds"),
                })
                notify_studio(
                    f"post-record-cancelled-{job['id']}",
                    "Post-record cancelled",
                    "Masters and proxies are not fully verified.",
                    enabled=getattr(self, "mac_notifications", True),
                )
                print(f"CANCELLED post-record job {job['id']}", flush=True)
            except Exception as exc:
                self.post_status = {
                    "state": "failed",
                    "jobId": job["id"],
                    "audio_backup": job.get("audio_backup"),
                    "local_take_dir": job.get("local_take_dir"),
                    "error": str(exc),
                    "failedAt": datetime.now().isoformat(timespec="seconds"),
                }
                print(f"ERROR post-record job {job['id']}: {exc}", flush=True)
                self._persist_runtime_state("postRecordVerification", {
                    "state": "failed",
                    "jobId": job["id"],
                    "audio_backup": job.get("audio_backup"),
                    "local_take_dir": job.get("local_take_dir"),
                    "error": str(exc),
                    "updatedAt": datetime.now().isoformat(timespec="seconds"),
                })
                notify_studio(
                    f"post-record-failed-{job['id']}",
                    "Post-record failed",
                    str(exc),
                    enabled=getattr(self, "mac_notifications", True),
                )
                notifier = getattr(self, "email_notifier", None)
                if notifier is not None:
                    notifier.notify_alert(
                        "post-record-failed",
                        "StudioOS alert: Post-record failed",
                        [str(exc)],
                        job_id=job["id"],
                    )
            finally:
                try:
                    if self.post_status.get("state") in {"failed", "cancelled"}:
                        self._save_job(job, self.post_status["state"])
                except RuntimeError as exc:
                    self.post_status.update(state="attention", error=str(exc))
                self.post_queue.task_done()

    def _post_progress(self, state: str, job_id: str, **initial) -> callable:
        if job_id in getattr(self, "delivery_jobs", {}):
            self._save_job(self.delivery_jobs[job_id], state)
        audio_metadata = {"audio_backup": self.post_status.get("audio_backup")}
        self.post_status = {"state": state, "jobId": job_id, "cancellable": True, **audio_metadata, **initial}

        def update(progress: dict) -> None:
            if self.post_cancel_event.is_set():
                self.post_status = {
                    **self.post_status,
                    "state": "cancelling",
                    "previousState": state,
                    "cancellable": False,
                }
                return
            self.post_status = {
                "state": state,
                "jobId": job_id,
                "cancellable": True,
                **audio_metadata,
                **initial,
                **progress,
            }

        return update

    def cancel_post_record(self) -> dict:
        with self.lock:
            state = self.post_status.get("state")
            if state not in ACTIVE_POST_STATES:
                raise RuntimeError("There is no active post-record task to cancel")
            self.post_cancel_event.set()
            saved = getattr(self, "delivery_jobs", {}).get(self.post_status.get("jobId"))
            if saved:
                self._save_job(saved, "cancelled")
            self.post_status = {
                **self.post_status,
                "state": "cancelling",
                "previousState": self.post_status.get("previousState", state),
                "cancellable": False,
                "cancelRequestedAt": datetime.now().isoformat(timespec="seconds"),
            }
            return {"ok": True, "action": "cancel-post-record", "postRecord": dict(self.post_status)}

    def acknowledge_post_record_attention(self) -> dict:
        """Dismiss a terminal historical receipt without touching any media."""
        with self.lock:
            if self.recording:
                raise RuntimeError("Cannot acknowledge post-record attention while recording")
            if self.post_status.get("state") in ACTIVE_POST_STATES:
                raise RuntimeError("Cannot acknowledge post-record attention while processing is active")
            persisted = self.storage_manager._state()
            verification = persisted.get("postRecordVerification") or {}
            previous_state = verification.get("state", "idle")
            if previous_state not in {"attention", "failed", "cancelled"}:
                raise RuntimeError("There is no terminal post-record attention to acknowledge")
            acknowledged_at = datetime.now().isoformat(timespec="seconds")
            self._persist_runtime_state("postRecordVerification", {
                "state": "acknowledged",
                "acknowledgedAt": acknowledged_at,
                "previousState": previous_state,
                "previousJobId": verification.get("jobId"),
                "audio_backup": verification.get("audio_backup"),
            })
            self.post_status = {"state": "idle"}
            self.last_result = {
                "ok": True,
                "action": "acknowledge-post-record-attention",
                "acknowledgedAt": acknowledged_at,
                "previousState": previous_state,
            }
            return dict(self.last_result)

    def _failed_recovery_mapping(self, ledger: SessionLedger, expected_duration: float) -> tuple[dict, dict] | None:
        """Return one explicitly evidenced failed mapping, never infer one from a green STOP."""
        for mapping in ledger.manifest.get("mapping") or []:
            channel = mapping["justInChannel"]
            evidence = (ledger.manifest.get("liveness") or {}).get(channel) or {}
            if not evidence:
                return mapping, {
                    "channel": channel,
                    "expectedDurationSeconds": expected_duration,
                    "observedDurationSeconds": 0,
                    "liveness": {"error": "No liveness evidence was persisted for this mapped channel"},
                    "probe": None,
                }
            files = evidence.get("files") or []
            probe = None
            if files:
                probe = probe_media(Path(files[-1]["path"]), self.ffprobe_path)
            failure = (
                bool(evidence.get("suspectedFailed"))
                or not bool(files)
                or (bool(files) and not bool((probe or {}).get("ok")))
            )
            if not failure:
                continue
            return mapping, {
                "channel": channel,
                "expectedDurationSeconds": expected_duration,
                "observedDurationSeconds": float((probe or {}).get("durationSeconds") or 0),
                "liveness": evidence,
                "probe": probe,
            }
        return None

    def _run_recovery_after_post(self, job: dict) -> dict | None:
        recovery_path = job.get("recoveryPath")
        if not recovery_path or not getattr(self, "recovery_worker", None) or not self.recovery_worker.enabled:
            return None
        ledger = SessionLedger.load(Path(recovery_path))
        started_at = float(job.get("sessionStartedAt") or 0)
        stopped_at = float(job.get("sessionStoppedAt") or 0)
        expected_duration = max(0.0, stopped_at - started_at) if started_at and stopped_at else 0.0
        failed = self._failed_recovery_mapping(ledger, expected_duration)
        if failed is None:
            ledger.transition("complete", recovery={"state": "not-required"})
            ledger.emit("ndi.validation_passed", {"recovery": "not-required"})
            self.recovery_ledger = ledger
            self._persist_recovery_session()
            return {"state": "not-required"}
        mapping, failed_ndi = failed
        ledger.transition("recovery_required", failedNdi=failed_ndi)
        ledger.emit("ndi.validation_failed", {"channel": failed_ndi["channel"]})
        try:
            result = self.recovery_worker.recover(ledger, mapping, failed_ndi)
        except RecoveryAttention as exc:
            ledger.transition("attention", recovery={"state": "attention", "error": str(exc)})
            ledger.emit("recovery.attention", {"error": str(exc)})
            self.recovery_ledger = ledger
            self._persist_recovery_session()
            return {"state": "attention", "error": str(exc)}
        self.recovery_ledger = ledger
        self._persist_recovery_session()
        return result

    def retry_failed_post_record(self, requested_files: list[str] | None = None) -> dict:
        """Retry only the last verified take. This never sends recorder controls."""
        with self.lock:
            if self.recording:
                raise RuntimeError("Post-record retry is unavailable while recording")
            if self.post_status.get("state") in ACTIVE_POST_STATES:
                raise RuntimeError("Post-record work is already active")
            saved = getattr(self, "delivery_jobs", {}).get(self.post_status.get("jobId"))
            if saved and saved["state"] in {"failed", "deferred", "cancelled", "attention"}:
                return self._enqueue_saved({**saved, "deferred": False})
            persisted = self.storage_manager._state()
            failed = persisted.get("postRecordVerification") or {}
            if failed.get("state") != "failed":
                raise RuntimeError("There is no failed post-record job to retry")
            take = (persisted.get("rodecasterCapacity") or {}).get("lastVerifiedTake") or {}
            try:
                started_at = datetime.fromisoformat(str(take["startedAt"])).timestamp()
                stopped_at = datetime.fromisoformat(str(take["stoppedAt"])).timestamp()
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("The failed take has no verified start/stop window") from exc

            candidates = []
            raw_candidates = [Path(item) for item in requested_files] if requested_files else movie_files(self.source_root, self.extensions)
            source_root = self.source_root.resolve()
            for item in raw_candidates:
                try:
                    item.resolve().relative_to(source_root)
                    stat = item.stat()
                except (OSError, ValueError):
                    continue
                if item.suffix.lower() not in self.extensions:
                    continue
                if started_at - 10 <= stat.st_mtime <= stopped_at + 10:
                    candidates.append(item)
            selected = []
            missing = []
            for channel in self.requested_names:
                matches = [item for item in candidates if channel.casefold() in item.name.casefold()]
                if not matches:
                    missing.append(channel)
                    continue
                selected.append(max(matches, key=lambda item: item.stat().st_mtime))
            if missing:
                raise RuntimeError(
                    "Post-record retry is blocked because the failed take is missing: " + ", ".join(missing)
                )

            original_id = str(failed.get("jobId") or datetime.now().strftime("%Y%m%d-%H%M%S"))
            job_id = f"{original_id}-retry"
            job = {
                "id": job_id,
                "files": selected,
                "notBefore": started_at - 10,
                "sessionStartedAt": started_at,
                "sessionStoppedAt": stopped_at,
                "recoveryPath": None,
                "audio_backup": failed.get("audio_backup"),
                "local_take_dir": failed.get("local_take_dir"),
            }
            self.post_cancel_event.clear()
            self.post_status = {
                "state": "queued",
                "jobId": job_id,
                "audio_backup": job.get("audio_backup"),
                "local_take_dir": job.get("local_take_dir"),
                "filesFound": len(selected),
                "retriedFrom": original_id,
                "queuedAt": datetime.now().isoformat(timespec="seconds"),
            }
            self._persist_runtime_state("postRecordVerification", {
                "state": "running",
                "jobId": job_id,
                "audio_backup": job.get("audio_backup"),
                "local_take_dir": job.get("local_take_dir"),
                "retriedFrom": original_id,
                "startedAt": datetime.now().isoformat(timespec="seconds"),
                "mastersVerified": False,
                "proxiesVerified": False,
            })
            self.post_queue.put(job)
            return {"ok": True, "action": "retry-post-record", **self.post_status}

    def _check_take_sync(self, job: dict, files: list[Path]) -> dict | None:
        if not getattr(self, "sync_check_enabled", True):
            return None
        report_path = None
        try:
            directory = job.get("local_take_dir")
            if not directory:
                directory = self.source_root / "TAKES" / (
                    datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
                )
            job["local_take_dir"] = str(directory)
            report_path = Path(directory) / "sync_report.json"
            backup = job.get("audio_backup") or {}
            reference = backup.get("file_path") if backup.get("ok") else None
            report = check_take_sync(
                files, ref_audio_path=reference,
                expected_fps=getattr(self, "sync_expected_fps", None),
                expected_sample_rate=getattr(self, "sync_expected_sample_rate", 48000),
            )
            camera_durations = [
                info["duration_sec"]
                for info in (report.get("files") or {}).values()
                if isinstance(info, dict) and info.get("has_video") and info.get("duration_sec") is not None
            ]
            if reference and camera_durations:
                expected_cam_sec = max(camera_durations)
                ref_info = (report.get("files") or {}).get(str(reference)) or {}
                audio_sec = ref_info.get("duration_sec")
                allowed_shortfall = max(3.0, expected_cam_sec * 0.02)
                if expected_cam_sec >= 3.0 and (audio_sec is None or expected_cam_sec - audio_sec > allowed_shortfall):
                    if audio_sec is None:
                        detail = (
                            f"Audio backup WAV duration is unreadable compared to camera take "
                            f"({expected_cam_sec:.2f}s)"
                        )
                    else:
                        detail = (
                            f"Audio backup WAV duration ({audio_sec:.2f}s) is incomplete compared to "
                            f"camera take ({expected_cam_sec:.2f}s; missing {expected_cam_sec - audio_sec:.2f}s)"
                        )
                    updated = dict(backup)
                    updated["ok"] = False
                    updated["duration_sec"] = round(audio_sec, 3) if audio_sec is not None else updated.get("duration_sec")
                    updated["camera_duration_sec"] = round(expected_cam_sec, 3)
                    updated["error"] = f"{updated['error']} | {detail}" if updated.get("error") else detail
                    job["audio_backup"] = updated
                    self.audio_backup_result = updated
                    self.audio_backup_error = updated["error"]
                    self._persist_runtime_state("audioBackup", updated)
                    if detail not in report["warnings"]:
                        report["warnings"].append(detail)
                    report["ok"] = False
            reference_sec = max(camera_durations + [audio_sec if reference and camera_durations and audio_sec else 0])
            if reference_sec is not None and camera_durations:
                cam_shortfall_limit = max(4.0, reference_sec * 0.08)
                truncated = []
                for file_key, info in (report.get("files") or {}).items():
                    if not (isinstance(info, dict) and info.get("has_video") and info.get("duration_sec") is not None):
                        continue
                    cam_sec = float(info["duration_sec"])
                    if reference_sec - cam_sec > cam_shortfall_limit:
                        truncated.append(f"{Path(file_key).name} ({cam_sec:.1f}s vs {reference_sec:.1f}s expected)")
                if truncated:
                    report["truncated_cameras"] = truncated
                    warning = "Truncated camera recording detected: " + ", ".join(truncated)
                    if warning not in report["warnings"]:
                        report["warnings"].append(warning)
                    report["ok"] = False
        except Exception as exc:
            report = {"ok": False, "warnings": [f"Sync check failed: {exc}"],
                      "files": {}, "offsets": {}}
            print(f"WARNING sync check (delivery unaffected): {exc}", flush=True)
        saved_path = None
        if report_path is not None:
            temporary = report_path.with_name(f".sync_report-{uuid.uuid4().hex}.tmp")
            try:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                temporary.replace(report_path)
                saved_path = str(report_path)
            except Exception as exc:
                report["ok"] = False
                report["warnings"].append(f"Could not write sync report: {exc}")
                print(f"WARNING sync report write (delivery unaffected): {exc}", flush=True)
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.last_sync_check = {
            "ok": report["ok"],
            "warnings": list(report["warnings"]),
            "offsets": report["offsets"],
            "truncated_cameras": list(report.get("truncated_cameras") or []),
            "report_path": saved_path,
        }
        return dict(self.last_sync_check)

    @staticmethod
    def _same_directory(left: Path, right: Path) -> bool:
        try:
            return left.resolve() == right.resolve()
        except OSError:
            return str(left) == str(right)

    def _deliver_audio_backup(self, job: dict) -> list[dict]:
        backup = job.get("audio_backup") or {}
        stems = backup.get("stem_files") or {}
        candidate_paths: list[Path] = []
        if stems:
            for stem in stems.values():
                raw = stem.get("file_path") if isinstance(stem, dict) else None
                if raw:
                    candidate_paths.append(Path(raw))
        elif backup.get("file_path"):
            candidate_paths.append(Path(backup["file_path"]))

        audio_files = [
            path for path in dict.fromkeys(candidate_paths)
            if path.is_file() and path.stat().st_size > 44
        ]
        if not audio_files:
            return []

        audio_delivery_root = getattr(self, "audio_delivery_root", None)
        progress = self._post_progress("copying_audio", job["id"], files=len(audio_files))
        if self.local_only or audio_delivery_root is None:
            receipts = [
                {
                    "source": str(path),
                    "destination": str(path),
                    "bytes": path.stat().st_size,
                    "skipped": True,
                    "verified": True,
                    "verification": "local-audio-backup",
                }
                for path in audio_files
            ]
            progress({"completedFiles": len(audio_files), "totalFiles": len(audio_files)})
            return receipts

        parents = {path.parent for path in audio_files}
        if len(parents) == 1:
            take_dir = next(iter(parents))
            audio_source_root = take_dir.parent if take_dir.parent != take_dir else take_dir
        else:
            audio_source_root = Path(os.path.commonpath([str(path.parent) for path in audio_files]))

        return copy_verified(
            audio_files,
            audio_source_root,
            audio_delivery_root,
            cancel_event=self.post_cancel_event,
            progress=progress,
        )

    def _process_post_job(self, job: dict) -> dict:
        files = list(job["files"])
        self.post_status = {**self.post_status, "audio_backup": job.get("audio_backup")}
        progress = self._post_progress("waiting_for_files", job["id"], filesFound=len(files))
        if job["id"] in getattr(self, "delivery_jobs", {}):
            files = self._settle_writers(job)
            if job.get("deferred"):
                self.post_status = {"state": "deferred", "jobId": job["id"], "ok": False}
                self._persist_runtime_state("postRecordVerification", self.post_status)
                return self.post_status
        elif files:
            try:
                files = stable_paths(
                    files,
                    stable_seconds=self.stable_seconds,
                    settle_timeout_seconds=self.settle_timeout_seconds,
                    cancel_event=self.post_cancel_event,
                )
            except PermissionError as exc:
                raise RuntimeError(
                    "V4 cannot read the recording files. Give the V4 Python service Full Disk Access in macOS Privacy & Security, then retry this post-record job."
                ) from exc
        else:
            # Just In can make the final .mov visible only after its API has
            # already reported stopped. Wait for that late-appearing final
            # file instead of treating the first empty snapshot as a take
            # with no media.
            files = stable_files(
                self.source_root,
                self.extensions,
                not_before=job.get("notBefore"),
                stable_seconds=self.stable_seconds,
                settle_timeout_seconds=self.settle_timeout_seconds,
            )
        if not files:
            raise RuntimeError(f"No stable recording files found for post-record job {job['id']}")

        result = {"jobId": job["id"], "sourceRoot": str(self.source_root),
                  "audio_backup": job.get("audio_backup")}
        if self.backup_root:
            progress = self._post_progress("backing_up", job["id"], files=len(files))
            result["backup"] = copy_verified(
                files,
                self.source_root,
                self.backup_root,
                cancel_event=self.post_cancel_event,
                progress=progress,
            )

        video_files = [item for item in files if item.suffix.lower() in self.proxy_extensions]
        proxy_started_at = datetime.now().isoformat(timespec="seconds")
        proxy_started_monotonic = time.monotonic()
        progress = self._post_progress(
            "creating_proxies",
            job["id"],
            files=len(video_files),
            proxyStartedAt=proxy_started_at,
        )
        result["proxiesCreated"] = create_proxies(
            video_files,
            self.source_root,
            self.proxy_working_root,
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
            height=self.proxy_height,
            video_bitrate=self.proxy_video_bitrate,
            audio_bitrate=self.proxy_audio_bitrate,
            audio_offset_ms=getattr(self, "proxy_audio_offset_ms", 0.0),
            max_workers=getattr(self, "proxy_parallel_workers", 3),
            cancel_event=self.post_cancel_event,
            progress=progress,
        )
        result["proxyTiming"] = {
            "startedAt": proxy_started_at,
            "completedAt": datetime.now().isoformat(timespec="seconds"),
            "elapsedSeconds": round(time.monotonic() - proxy_started_monotonic, 1),
            "sourceCount": len(video_files),
        }
        proxy_files = [Path(receipt["proxy"]) for receipt in result["proxiesCreated"]]
        progress = self._post_progress("copying_proxies", job["id"], files=len(proxy_files))
        proxy_delivery_root = getattr(self, "proxy_delivery_root", self.proxy_working_root)
        proxies_local = self.local_only or self._same_directory(self.proxy_working_root, proxy_delivery_root)
        if proxies_local:
            result["proxiesDelivered"] = [
                {
                    "source": item.get("source"),
                    "destination": item.get("proxy"),
                    "bytes": item.get("bytes"),
                    "skipped": item.get("skipped", False),
                    "verified": item.get("verified", False),
                    "verification": "ffprobe-local",
                }
                for item in result["proxiesCreated"]
            ]
            progress({"completedFiles": len(proxy_files), "totalFiles": len(proxy_files)})
        else:
            result["proxiesDelivered"] = copy_verified(
                proxy_files,
                self.proxy_working_root,
                proxy_delivery_root,
                cancel_event=self.post_cancel_event,
                progress=progress,
            )

        result["audioDelivered"] = self._deliver_audio_backup(job)

        progress = self._post_progress("copying_masters", job["id"], files=len(files))
        delivery_root = getattr(self, "delivery_root", self.source_root)
        masters_local = self.local_only or self._same_directory(self.source_root, delivery_root)
        if masters_local:
            result["masters"] = [
                {
                    "source": str(item),
                    "destination": str(item),
                    "bytes": item.stat().st_size,
                    "skipped": True,
                    "verified": True,
                    "verification": "stable-local-source",
                }
                for item in files
            ]
            progress({"completedFiles": len(files), "totalFiles": len(files)})
        else:
            result["masters"] = copy_verified(
                files,
                self.source_root,
                delivery_root,
                cancel_event=self.post_cancel_event,
                progress=progress,
            )
        result["sync_check"] = self._check_take_sync(job, files)
        result["audio_backup"] = job.get("audio_backup")
        if self.post_cancel_event.is_set():
            raise OperationCancelled("Post-record cancelled during sync analysis")
        result["recovery"] = self._run_recovery_after_post(job)
        result["completedAt"] = datetime.now().isoformat(timespec="seconds")
        audio_delivered = result["audioDelivered"]
        masters_verified, proxies_verified, audio_verified, terminal_state = verdict(job, files, result)
        result.update(state=terminal_state, ok=terminal_state == "complete")
        if self.post_cancel_event.is_set():
            raise OperationCancelled("Cancelled during verification")
        verification = {
            "state": terminal_state,
            "ok": result["ok"],
            "verificationErrors": result["verificationErrors"],
            "receipts": result["masters"] + result["proxiesDelivered"] + audio_delivered,
            "jobId": job["id"],
            "completedAt": result["completedAt"],
            "audio_backup": job.get("audio_backup"),
            "local_take_dir": job.get("local_take_dir"),
            "sync_check": result.get("sync_check"),
            "mastersVerified": masters_verified,
            "proxiesVerified": proxies_verified,
            "audioVerified": audio_verified,
            "masterCount": len(result.get("masters") or []),
            "proxyCount": len(result.get("proxiesDelivered") or []),
            "audioCount": len(audio_delivered),
            "proxyTiming": result.get("proxyTiming"),
            "masterPaths": [item.get("destination") for item in result.get("masters") or []],
            "proxyPaths": [item.get("destination") for item in result.get("proxiesDelivered") or []],
            "audioPaths": [item.get("destination") for item in audio_delivered],
        }
        with getattr(self, "lock", None) or threading.RLock():
            if self.post_cancel_event.is_set():
                raise OperationCancelled("Cancelled before terminal commit")
            if hasattr(self, "delivery_jobs"):
                self._save_job(job, terminal_state, verification)
            else:
                self._persist_runtime_state("postRecordVerification", verification)
            self.post_status = {**result, "state": terminal_state}
            self.last_result = {**result, "action": "post-record"}
        if terminal_state == "attention":
            notify_studio(
                f"post-record-attention-{job['id']}",
                "Post-record needs attention",
                "Master or proxy verification did not pass.",
                enabled=getattr(self, "mac_notifications", True),
            )
            notifier = getattr(self, "email_notifier", None)
            if notifier is not None:
                notifier.notify_alert(
                    "post-record-attention",
                    "StudioOS alert: Post-record verification needs attention",
                    ["Master, proxy, or audio verification did not pass."],
                    job_id=job["id"],
                )
        elif terminal_state == "complete":
            notifier = getattr(self, "email_notifier", None)
            if notifier is not None:
                notifier.clear_alert_state()
                provider = str((getattr(self, "config", {}).get("delivery") or {}).get("provider") or "LucidLink")
                result["notification"] = notifier.notify_post_record_complete(
                    job["id"],
                    result,
                    local_only=self.local_only,
                    delivery_provider=provider,
                )
                self.post_status["notification"] = result["notification"]
            if getattr(self, "retention_enabled", False) and not self.local_only:
                try:
                    self.prune_local_media(dry_run=True)
                except Exception as exc:
                    print(f"WARNING automatic verified retention failed (delivery unaffected): {exc}", flush=True)
            if getattr(self, "notify_post_success", False):
                notify_studio(
                    f"post-record-complete-{job['id']}",
                    "Post-record complete",
                    f"{len(result.get('masters') or [])} masters finalised and {len(result.get('proxiesDelivered') or [])} playable proxies verified in the Mac recording workspace.",
                    enabled=getattr(self, "mac_notifications", True),
                )
        print(json.dumps(self.last_result, sort_keys=True), flush=True)
        return result

    def ingest(self) -> dict:
        if not self.source_root.is_dir() or not is_volume_mounted(self.source_root):
            raise RuntimeError(f"Source recording directory is not mounted: {self.source_root}")
        not_before = (self.session_started_at or (time.time() - 86400)) - 10
        files = stable_files(
            self.source_root,
            self.extensions,
            not_before=not_before,
            stable_seconds=self.stable_seconds,
            settle_timeout_seconds=self.settle_timeout_seconds,
        )
        if not files:
            raise RuntimeError(f"No stable Just In Mac Lite NDI movie files found under {self.source_root}")
        job = {"id": datetime.now().strftime("%Y%m%d-%H%M%S-manual"), "files": files}
        processed = self._process_post_job(job)
        result = {"ok": True, "action": "ingest", **processed}
        self.last_result = result
        return result


class Handler(BaseHTTPRequestHandler):
    bridge: Bridge
    disable_nagle_algorithm = True
    wbufsize = -1

    def address_string(self) -> str:
        return self.client_address[0]

    def log_message(self, format: str, *args) -> None:
        return

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _file(self, path: Path, content_type: str) -> None:
        body = path.read_bytes()
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _body(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0")
        length = int(raw_len)
        if length < 0:
            raise ValueError("Invalid negative Content-Length")
        if not length:
            return {}
        parsed = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._file(Path(__file__).with_name("dashboard.html"), "text/html; charset=utf-8")
            return
        if path == "/dashboard.js":
            self._file(Path(__file__).with_name("dashboard.js"), "text/javascript; charset=utf-8")
            return
        if path == "/v4/status":
            self._json(200, self.bridge.status())
            return
        if path == "/v4/audio/levels":
            query = parse_qs(parsed.query)
            auto_monitor = query.get("monitor", ["0"])[0] in {"1", "true", "yes"}
            if getattr(getattr(self.bridge, "orchestrator", None), "_maintenance", None):
                auto_monitor = False
            self._json(200, self.bridge.audio_levels(auto_monitor=auto_monitor))
            return
        if path == "/v4/storage":
            self._json(200, self.bridge.storage_report())
            return
        if path == "/studio/state":
            orch = getattr(self.bridge, "orchestrator", None)
            self._json(200, orch.status() if orch is not None else {"enabled": False, "state": "standby"})
            return
        self._json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        print(f"{datetime.now().isoformat(timespec='seconds')} POST {self.path}", flush=True)
        try:
            body = self._body()
            orch = getattr(self.bridge, "orchestrator", None)
            def perform():
                if self.path == "/v4/prepare":
                    result = self.bridge.prepare()
                elif self.path == "/v4/capacity/confirm":
                    result = self.bridge.confirm_rodecaster_capacity(float(body.get("remainingMinutes")), str(body.get("source", "")))
                elif self.path == "/v4/capacity/override":
                    result = self.bridge.override_rodecaster_capacity(str(body.get("phrase", "")), str(body.get("reason", "")))
                elif self.path == "/v4/capacity/recover":
                    result = self.bridge.recover_rodecaster_capacity()
                elif self.path == "/v4/storage/refresh":
                    result = self.bridge.storage_report(refresh_sony=True)
                elif self.path == "/v4/storage/rodecaster-archive":
                    result = self.bridge.start_rodecaster_cleanup()
                elif self.path == "/v4/storage/prune":
                    dry_run = body.get("dryRun") if "dryRun" in body else None
                    retain_days = float(body["retainDays"]) if body.get("retainDays") is not None else None
                    result = self.bridge.prune_local_media(dry_run=dry_run, retain_days=retain_days)
                elif self.path == "/v4/files/open":
                    result = self.bridge.open_delivered_files(str(body.get("target", "all")))
                elif self.path == "/v4/audio/monitor":
                    result = self.bridge.set_audio_monitor(bool(body.get("enabled", False)))
                elif self.path == "/v4/record/start":
                    result = self.bridge.start_recording(str(body.get("proposedFilename", "")))
                elif self.path == "/v4/record/stop":
                    defer_upload = bool(body.get("deferUpload", False))
                    result = self.bridge.stop_recording(defer_upload=True) if defer_upload else self.bridge.stop_recording()
                elif self.path == "/v4/record/no-camera/arm":
                    result = self.bridge.arm_no_camera_recording(synchronous=bool(body.get("synchronous", False)))
                elif self.path == "/v4/record/no-camera/start":
                    result = self.bridge.start_no_camera_recording()
                elif self.path == "/v4/record/no-camera/stop":
                    result = self.bridge.stop_no_camera_recording()
                elif self.path == "/v4/record/no-camera/acknowledge":
                    result = self.bridge.acknowledge_no_camera_attention()
                elif self.path == "/v4/record/recover-failed-stop":
                    result = self.bridge.recover_failed_stop(
                        body.get("rodecasterConfirmedOff") is True,
                        str(body.get("rodecasterConfirmationSource", "")),
                    )
                elif self.path == "/v4/post-record/cancel":
                    result = self.bridge.cancel_post_record()
                elif self.path == "/v4/post-record/acknowledge":
                    result = self.bridge.acknowledge_post_record_attention()
                elif self.path == "/v4/post-record/retry":
                    files = body.get("files")
                    if files is not None and not isinstance(files, list):
                        raise ValueError("Post-record retry files must be a list")
                    result = self.bridge.retry_failed_post_record(files)
                elif self.path in ("/v4/ingest", "/v4/copy"):
                    result = self.bridge.ingest()
                elif self.path == "/studio/arm":
                    result = self.bridge.orchestrator.arm(
                        skip_cameras=bool(body.get("skipCameras", False)),
                        synchronous=bool(body.get("synchronous", False)),
                    )
                elif self.path == "/studio/record":
                    result = self.bridge.orchestrator.record(
                        skip_cameras=bool(body.get("skipCameras", False)),
                        proposed_filename=str(body.get("proposedFilename", "")),
                    )
                elif self.path == "/studio/stop":
                    defer_upload = bool(body.get("deferUpload", False))
                    result = self.bridge.orchestrator.stop(defer_upload=True) if defer_upload else self.bridge.orchestrator.stop()
                elif self.path == "/studio/cams-off":
                    result = self.bridge.orchestrator.cams_off()
                elif self.path.startswith("/studio/maintenance/"):
                    if self.client_address[0] not in {"127.0.0.1", "::1"}:
                        raise RuntimeError("Local maintenance only")
                    action = self.path.split("/")[-1]
                    if action == "begin":
                        result = orch.begin_maintenance()
                    elif action in {"end", "validate"}:
                        result = orch.maintenance_operation(body.get("token"), "release" if action == "end" else action)
                    else:
                        raise ValueError("Invalid maintenance action")
                elif self.path == "/studio/reconcile":
                    result = self.bridge.orchestrator.reconcile_midi(
                        body.get("recording"), body.get("operator"), body.get("takeId"))
                else:
                    raise ValueError("Unknown command")
                return result
            result = orch.command(self.path, body, perform) if orch else perform()
            if "/maintenance/" not in self.path:
                print(json.dumps(result, sort_keys=True), flush=True)
            self._json(200, result)
        except (RuntimeError, ValueError, TypeError, OSError) as exc:
            notify_request_failure(self.path, exc, enabled=getattr(self.bridge, "mac_notifications", True))
            print(f"ERROR {self.path}: {exc}", flush=True)
            self._json(409, {"ok": False, "error": str(exc)})
        except JustControlApiError as exc:
            notify_request_failure(self.path, exc, enabled=getattr(self.bridge, "mac_notifications", True))
            print(f"ERROR {self.path}: {exc}; status={exc.status}; body={exc.body}", flush=True)
            self._json(502, {"ok": False, "error": str(exc), "status": exc.status, "body": exc.body})


class StudioHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a 64-slot TCP listen backlog and zero DNS lookups on bind."""
    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        # Bypass HTTPServer's socket.getfqdn() reverse-DNS lookup, which can stall on macOS.
        super(HTTPServer, self).server_bind()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def main() -> None:
    parser = argparse.ArgumentParser(description="FX30 Just In Mac Lite NDI v4 local-only bridge")
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    parser.add_argument("--port", type=int, help="Override the configured bridge port")
    parser.add_argument("--open-dashboard", action="store_true")
    args = parser.parse_args()
    config = load_config(Path(args.config))
    bridge_config = config.get("bridge", {})
    port = args.port if args.port is not None else int(bridge_config.get("port", 3060))
    server = StudioHTTPServer((bridge_config.get("host", "127.0.0.1"), port), Handler)
    Handler.bridge = Bridge(config)
    dashboard_url = f"http://{server.server_address[0]}:{server.server_address[1]}/"
    print(f"Just In Mac Lite NDI v4 local-only listening on {dashboard_url}", flush=True)
    if args.open_dashboard:
        threading.Timer(0.4, webbrowser.open, args=(dashboard_url,)).start()
    def terminate_bridge(_signum, _frame):
        raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, terminate_bridge)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        with Handler.bridge.lock:
            Handler.bridge._stop_recording_watchdog()
            recorder = Handler.bridge.audio_backup
            if recorder is not None:
                recorder.stop_monitor()
                if recorder.process is not None or getattr(recorder, "capture_process", None) is not None:
                    Handler.bridge._stop_audio_backup()
        server.server_close()


if __name__ == "__main__":
    main()
