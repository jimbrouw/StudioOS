"""Headless CoreAudio HAL + FFmpeg WAV backup and digital-silence monitoring (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)

# RØDECaster Pro II 20-channel USB Main Multitrack (firmware v1.7.3+) exposes
# Ch 1-2 (c0, c1) as Main Stereo Mix and each fader as a stereo pair:
# Fader 1 / Mic 1 = Ch 3-4 (c2, c3), Fader 2 / Mic 2 = Ch 5-6 (c4, c5),
# Fader 3 / Mic 3 = Ch 7-8 (c6, c7).
DEFAULT_STEM_MAP = {
    "main_mix": "pan=stereo|c0=c0|c1=c1",
    "mic1": "pan=mono|c0=c2",
    "mic2": "pan=mono|c0=c4",
    "mic3": "pan=mono|c0=c6",
}

VALID_BACKENDS = {"coreaudio", "avfoundation"}


def wav_duration_seconds(path, ffprobe_path=None):
    """Return WAV audio duration in seconds from RIFF/RF64 headers, with ffprobe fallback."""
    if not path:
        return None
    file_path = Path(path)
    try:
        if not file_path.is_file() or file_path.stat().st_size <= 44:
            return None
        with file_path.open("rb") as handle:
            header = handle.read(12)
            if len(header) < 12:
                return None
            riff_id, _riff_size, wave_id = struct.unpack("<4sI4s", header)
            if riff_id not in (b"RIFF", b"RF64") or wave_id != b"WAVE":
                return _ffprobe_duration_seconds(file_path, ffprobe_path)

            byte_rate = None
            data_size = None
            ds64_data_size = None

            while True:
                chunk_hdr = handle.read(8)
                if len(chunk_hdr) < 8:
                    break
                chunk_id, chunk_size = struct.unpack("<4sI", chunk_hdr)
                if chunk_id == b"ds64" and chunk_size >= 24:
                    payload = handle.read(24)
                    if len(payload) < 24:
                        break
                    _riff64, ds64_data_size, _sample_count = struct.unpack("<QQQ", payload)
                    remaining = chunk_size - 24
                    if remaining > 0:
                        handle.seek(remaining, os.SEEK_CUR)
                elif chunk_id == b"fmt " and chunk_size >= 16:
                    payload = handle.read(16)
                    if len(payload) < 16:
                        break
                    _fmt, _channels, _rate, byte_rate, _align, _bits = struct.unpack("<HHIIHH", payload)
                    remaining = chunk_size - 16
                    if remaining > 0:
                        handle.seek(remaining, os.SEEK_CUR)
                elif chunk_id == b"data":
                    if chunk_size == 0xFFFFFFFF and ds64_data_size is not None:
                        data_size = ds64_data_size
                    elif chunk_size != 0xFFFFFFFF:
                        data_size = chunk_size
                    break
                else:
                    handle.seek(chunk_size, os.SEEK_CUR)

                if chunk_size % 2 == 1:
                    handle.seek(1, os.SEEK_CUR)

            if byte_rate and byte_rate > 0 and data_size and data_size > 0:
                return round(data_size / byte_rate, 6)
    except OSError:
        return None
    return _ffprobe_duration_seconds(file_path, ffprobe_path)


def _ffprobe_duration_seconds(file_path, ffprobe_path=None):
    ffprobe = ffprobe_path or shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    try:
        completed = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if completed.returncode != 0:
            return None
        value = float((completed.stdout or "").strip())
        return round(value, 6) if value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def resolve_coreaudio_helper(explicit_path=None):
    """Locate the bundled or compiled CoreAudio HAL capture helper binary."""
    if explicit_path:
        return str(explicit_path)

    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "coreaudio_capture")
    here = Path(__file__).resolve().parent
    candidates.append(here / "coreaudio_capture")
    candidates.append(here / "bin" / "coreaudio_capture")

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    source = here / "coreaudio_capture.c"
    if sys.platform == "darwin" and source.is_file():
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
        cached = Path(tempfile.gettempdir()) / f"studioos_coreaudio_capture_{digest}"
        if cached.is_file() and os.access(cached, os.X_OK):
            return str(cached)
        clang = shutil.which("clang") or "/usr/bin/clang"
        if Path(clang).is_file():
            tmp_out = cached.with_name(f".{cached.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                result = subprocess.run(
                    [clang, "-O2", "-Wall", "-Wextra",
                     "-framework", "CoreAudio", "-framework", "CoreFoundation",
                     str(source), "-o", str(tmp_out)],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                if result.returncode == 0 and tmp_out.is_file():
                    os.chmod(tmp_out, 0o755)
                    tmp_out.replace(cached)
                    return str(cached)
                LOG.warning("Failed to compile coreaudio_capture.c: %s", (result.stderr or "").strip())
            except Exception as exc:
                LOG.warning("Failed to compile coreaudio_capture.c: %s", exc)
            finally:
                try:
                    tmp_out.unlink(missing_ok=True)
                except OSError:
                    pass
    return str(here / "coreaudio_capture")


class AudioBackupRecorder:
    def __init__(self, device_match="RODECaster Pro II", silence_db=-90,
                 silence_seconds=5, auto_reset_coreaudio=False, reset_cooldown_seconds=300,
                 split_stems=True, stem_map=None, backend="coreaudio",
                 capture_helper=None, buffer_seconds=16,
                 duration_tolerance_seconds=2.0, duration_tolerance_ratio=0.01,
                 min_check_duration_seconds=3.0):
        self.ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        self.ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
        self.device_match = str(device_match)
        self.silence_db = float(silence_db)
        self.silence_seconds = float(silence_seconds)
        if not self.device_match.strip() or self.silence_seconds <= 0:
            raise ValueError("Audio device match must be nonempty and silence duration positive")
        self.backend = str(backend).strip().lower()
        if self.backend not in VALID_BACKENDS:
            raise ValueError(f"Audio backup backend must be one of: {', '.join(sorted(VALID_BACKENDS))}")
        self._explicit_capture_helper = capture_helper
        self.capture_helper = str(capture_helper) if capture_helper else None
        self.buffer_seconds = max(4.0, min(60.0, float(buffer_seconds)))
        self.duration_tolerance_seconds = max(0.0, float(duration_tolerance_seconds))
        self.duration_tolerance_ratio = max(0.0, float(duration_tolerance_ratio))
        self.min_check_duration_seconds = max(0.0, float(min_check_duration_seconds))
        self.auto_reset_coreaudio = bool(auto_reset_coreaudio)
        self.reset_cooldown_seconds = max(1, float(reset_cooldown_seconds))
        self.split_stems = bool(split_stems)
        self.stem_map = dict(DEFAULT_STEM_MAP)
        if self.split_stems and stem_map is not None:
            if not isinstance(stem_map, dict) or stem_map.keys() - DEFAULT_STEM_MAP.keys():
                raise ValueError("Audio stem map must use main_mix, mic1, mic2, or mic3")
            for name, pan in stem_map.items():
                layout = "stereo" if name == "main_mix" else "mono"
                if not isinstance(pan, str) or not pan.startswith(f"pan={layout}|") or any(
                    char in pan for char in ",;[]"
                ):
                    raise ValueError(f"Audio stem {name} must specify a {layout} pan filter")
            self.stem_map.update(stem_map)
        self._last_reset = None
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self._capture_ready = threading.Event()
        self.process = None
        self.capture_process = None
        self.monitor_process = None
        self.thread = None
        self.capture_thread = None
        self.monitor_thread = None
        self._monitor_stopping = threading.Event()
        self._monitor_last_poll = 0.0
        self._monitor_last_attempt = None
        self._live_levels = None
        self.device_found = False
        self._device_info = None
        self.file_path = None
        self._stem_paths = {}
        self.silence_alert = False
        self.silence_events = []
        self.process_crashed = False
        self.last_error = None
        self._stderr_tail = deque(maxlen=12)
        self._capture_stderr_tail = deque(maxlen=12)
        self._capture_stats = {}
        self._started_monotonic = None
        self._stop_result = None

    def _get_capture_helper(self):
        if self.capture_helper is None:
            self.capture_helper = resolve_coreaudio_helper(self._explicit_capture_helper)
        return self.capture_helper

    def _required_channels(self):
        if not self.split_stems:
            return 1
        max_index = 0
        for pan in self.stem_map.values():
            for expr in pan.split("|")[1:]:
                rhs = expr.split("=", 1)[1] if "=" in expr else expr
                for match in re.finditer(r"\bc(\d+)\b", rhs):
                    max_index = max(max_index, int(match.group(1)))
        return max_index + 1

    def _meter_channel_map(self):
        """Return ordered (key, label, channel_index) tuples derived from stem_map."""
        friendly = {"mic1": "Mic 1", "mic2": "Mic 2", "mic3": "Mic 3"}
        entries = []
        if self.split_stems:
            for name, pan in self.stem_map.items():
                exprs = pan.split("|")[1:]
                indices = []
                for expr in exprs:
                    rhs = expr.split("=", 1)[1] if "=" in expr else expr
                    match = re.search(r"\bc(\d+)\b", rhs)
                    if match:
                        indices.append(int(match.group(1)))
                if name == "main_mix":
                    if len(indices) >= 1:
                        entries.append(("main_l", "Main L", indices[0]))
                    if len(indices) >= 2:
                        entries.append(("main_r", "Main R", indices[1]))
                elif indices:
                    entries.append((name, friendly.get(name, name), indices[0]))
        if not entries:
            entries = [("main_l", "Main L", 0), ("main_r", "Main R", 1)]
        return entries

    def _update_levels(self, payload):
        peaks = payload.get("peaks_db") or []
        rms = payload.get("rms_db") or []
        meters = []
        for key, label, idx in self._meter_channel_map():
            peak_db = float(peaks[idx]) if idx < len(peaks) else -96.0
            rms_db = float(rms[idx]) if idx < len(rms) else -96.0
            meters.append({
                "key": key,
                "label": label,
                "channel_index": idx,
                "peak_db": round(peak_db, 1),
                "rms_db": round(rms_db, 1),
                "clipping": peak_db >= -0.5,
            })
        with self._lock:
            self._live_levels = {
                "updated_monotonic": time.monotonic(),
                "elapsed_sec": round(float(payload.get("elapsed_sec") or 0.0), 2),
                "dropped_frames": int(payload.get("dropped_frames") or 0),
                "monitor_only": bool(payload.get("monitor_only", False)),
                "meters": meters,
            }

    def start_monitor(self):
        """Start lightweight CoreAudio-only VU metering while idle (no disk I/O or FFmpeg)."""
        if self.backend != "coreaudio":
            return False
        with self._lock:
            if self._active_capture():
                return False
            if self.monitor_process is not None and self.monitor_process.poll() is None:
                return True
            now = time.monotonic()
            if self._monitor_last_attempt is not None and now - self._monitor_last_attempt < 3.0:
                return False
            self._monitor_last_attempt = now
        device = self.detect_device()
        if not device or not isinstance(device, dict):
            return False
        try:
            helper = self._get_capture_helper()
            self._monitor_stopping.clear()
            proc = subprocess.Popen(
                [
                    helper,
                    "--device-uid", str(device["uid"]),
                    "--expected-channels", str(int(device["channels"])),
                    "--expected-sample-rate", str(int(device["sample_rate"])),
                    "--monitor-only",
                    "--meter-interval-ms", "100",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            with self._lock:
                self.monitor_process = proc
                self._monitor_last_poll = time.monotonic()
            thread = threading.Thread(
                target=self._read_monitor_stderr,
                args=(proc,),
                name="rodecaster-vu-monitor",
                daemon=True,
            )
            self.monitor_thread = thread
            thread.start()
            return True
        except Exception as exc:
            LOG.debug("Idle VU monitor could not start: %s", exc)
            return False

    def stop_monitor(self):
        """Stop idle VU metering cleanly so recording or shutdown can proceed immediately."""
        self._monitor_stopping.set()
        with self._lock:
            proc = self.monitor_process
            thread = self.monitor_thread
            self.monitor_process = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except OSError:
                    pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    def _read_monitor_stderr(self, proc):
        try:
            for raw_line in proc.stderr:
                line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
                text = line.strip()
                if text.startswith("LEVELS "):
                    try:
                        payload = json.loads(text[7:])
                        if isinstance(payload, dict) and not self._active_capture():
                            self._update_levels(payload)
                    except json.JSONDecodeError:
                        pass
                # Auto-stop idle monitor if no dashboard has polled for >20 seconds.
                if not self._monitor_stopping.is_set() and (time.monotonic() - self._monitor_last_poll) > 20.0:
                    try:
                        proc.send_signal(signal.SIGTERM)
                    except OSError:
                        pass
                    break
            proc.wait()
        except Exception:
            pass
        finally:
            with self._lock:
                if self.monitor_process is proc:
                    self.monitor_process = None

    def live_levels(self, *, auto_monitor=False):
        """Return live VU meter levels and real-time recording bytes/health for the dashboard."""
        now = time.monotonic()
        with self._lock:
            recording = bool(
                self.process is not None and self.process.poll() is None
                and (self.capture_process is None or self.capture_process.poll() is None)
                and not self._stopping.is_set()
            )
            monitoring = bool(
                not recording
                and self.monitor_process is not None
                and self.monitor_process.poll() is None
            )
            if auto_monitor:
                self._monitor_last_poll = now
        if auto_monitor and not recording and not monitoring:
            if self.start_monitor():
                monitoring = True

        with self._lock:
            live = deepcopy(self._live_levels) if self._live_levels else None
            stem_paths = dict(self._stem_paths)
            file_path = self.file_path
            device_name = (self._device_info or {}).get("name")
            started_monotonic = self._started_monotonic
            dropped_stats = int(self._capture_stats.get("dropped_frames", 0) or 0)
            silence_alert = self.silence_alert
            process_crashed = self.process_crashed
            last_error = self.last_error
            device_found = self.device_found

        total_bytes = 0
        main_bytes = 0
        if stem_paths:
            for name, path in stem_paths.items():
                sz = self._wav_size(path)
                total_bytes += sz
                if name == "main_mix":
                    main_bytes = sz
        elif file_path:
            main_bytes = self._wav_size(file_path)
            total_bytes = main_bytes

        stale = True
        meters = [
            {"key": key, "label": label, "channel_index": idx, "peak_db": -96.0, "rms_db": -96.0, "clipping": False}
            for key, label, idx in self._meter_channel_map()
        ]
        elapsed_sec = 0.0
        dropped_frames = dropped_stats
        if live is not None:
            age = now - float(live.get("updated_monotonic", 0.0))
            if age <= 2.0 and (recording or monitoring):
                stale = False
                meters = live["meters"]
                elapsed_sec = live["elapsed_sec"]
                if recording:
                    dropped_frames = max(dropped_frames, int(live.get("dropped_frames", 0)))
        if recording and elapsed_sec == 0.0 and started_monotonic is not None:
            elapsed_sec = round(max(0.0, now - started_monotonic), 2)

        tcc_silent_zero_suspect = bool(
            not stale
            and (recording or monitoring)
            and device_found
            and elapsed_sec >= 2.0
            and meters
            and all(float(m.get("peak_db", -96.0)) <= -95.9 and float(m.get("rms_db", -96.0)) <= -95.9 for m in meters)
        )

        return {
            "recording": recording,
            "monitoring": monitoring,
            "mode": "recording" if recording else ("monitoring" if monitoring else "idle"),
            "backend": self.backend,
            "device_found": device_found,
            "device_name": device_name,
            "elapsed_sec": elapsed_sec,
            "bytes": total_bytes,
            "main_mix_bytes": main_bytes,
            "dropped_frames": dropped_frames,
            "silence_alert": silence_alert,
            "tcc_silent_zero_suspect": tcc_silent_zero_suspect,
            "process_crashed": process_crashed,
            "last_error": last_error,
            "stale": stale,
            "meters": meters,
        }

    def _active_capture(self):
        return bool(
            (self.process is not None and self.process.poll() is None)
            or (self.capture_process is not None and self.capture_process.poll() is None)
        )

    def _preserve_capture_error(self):
        return bool(self._active_capture() or self.process_crashed)

    def detect_device(self):
        """Discover matching audio input device via CoreAudio HAL (or AVFoundation fallback)."""
        if self.backend == "coreaudio":
            return self._detect_coreaudio_device()
        return self._detect_avfoundation_device()

    def _detect_coreaudio_device(self):
        try:
            helper = self._get_capture_helper()
            result = subprocess.run(
                [helper, "--list-devices"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(f"CoreAudio device listing failed ({result.returncode}): {detail}")
            devices = json.loads(result.stdout or "[]")
            needle = self.device_match.casefold()
            matches = []
            for dev in devices:
                name = str(dev.get("name") or "")
                channels = int(dev.get("channels") or 0)
                if channels > 0 and needle in name.casefold():
                    matches.append({
                        "id": int(dev.get("id", 0)),
                        "uid": str(dev.get("uid") or ""),
                        "name": name,
                        "channels": channels,
                        "sample_rate": int(round(float(dev.get("sample_rate") or 0))),
                    })
            if not matches:
                raise RuntimeError(f"CoreAudio audio device not found: {self.device_match}")
            best = max(matches, key=lambda d: (d["name"].casefold() == needle, d["channels"]))
            with self._lock:
                self.device_found = True
                self._device_info = dict(best)
                # A presence check must not erase a capture failure.
                if not self._preserve_capture_error():
                    self.last_error = None
            return best
        except Exception as exc:
            with self._lock:
                self.device_found = False
                self._device_info = None
                if not self._preserve_capture_error():
                    self.last_error = str(exc)
            LOG.warning("Audio backup device detection failed: %s", exc)
            return None

    def _detect_avfoundation_device(self):
        """AVFoundation lists video and audio indices separately; match audio only."""
        try:
            result = subprocess.run(
                [self.ffmpeg, "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                capture_output=True, text=True, timeout=15, check=False,
            )
            in_audio = False
            for line in (result.stderr or "").splitlines():
                if "AVFoundation audio devices:" in line:
                    in_audio = True
                    continue
                if "AVFoundation video devices:" in line:
                    in_audio = False
                match = re.search(r"\[(\d+)\]\s+(.+)$", line)
                if in_audio and match and self.device_match.casefold() in match[2].casefold():
                    with self._lock:
                        self.device_found = True
                        if not self._preserve_capture_error():
                            self.last_error = None
                    return int(match[1])
            raise RuntimeError(f"AVFoundation audio device not found: {self.device_match}")
        except Exception as exc:
            with self._lock:
                self.device_found = False
                if not self._preserve_capture_error():
                    self.last_error = str(exc)
            LOG.warning("Audio backup device detection failed: %s", exc)
            return None

    def start(self, local_take_dir):
        if (self.process is not None and self.process.poll() is None) or (
            self.capture_process is not None and self.capture_process.poll() is None
        ):
            raise RuntimeError("Audio backup is already recording")
        if (self.thread is not None and self.thread.is_alive()) or (
            self.capture_thread is not None and self.capture_thread.is_alive()
        ):
            raise RuntimeError("Previous audio backup monitor is still stopping")
        # Stop idle VU monitor cleanly before taking ownership of recording capture.
        self.stop_monitor()
        with self._lock:
            self.file_path = None
            self._stem_paths = {}
            self.silence_alert = False
            self.silence_events = []
            self.process_crashed = False
            self.last_error = None
            self._stop_result = None
            self._capture_stats = {}
            self._live_levels = None
            self._started_monotonic = None
            self._stderr_tail.clear()
            self._capture_stderr_tail.clear()
        self.process = None
        self.capture_process = None
        self.thread = None
        self.capture_thread = None
        self._stopping.clear()
        self._ready.clear()
        self._capture_ready.clear()

        device = self.detect_device()
        if device is None:
            return False

        try:
            directory = Path(local_take_dir)
            directory.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            with self._lock:
                if self.split_stems:
                    self._stem_paths = {
                        name: str(directory / f"rodecaster_{name}_{timestamp}.wav")
                        for name in self.stem_map
                    }
                    self.file_path = self._stem_paths["main_mix"]
                else:
                    self.file_path = str(directory / f"rodecaster_backup_{timestamp}.wav")

            if self.backend == "coreaudio":
                return self._start_coreaudio(device)
            return self._start_avfoundation(device)
        except Exception as exc:
            self.last_error = str(exc)
            LOG.warning("Audio backup could not start: %s", exc)
            if (self.process is not None and self.process.poll() is None) or (
                self.capture_process is not None and self.capture_process.poll() is None
            ):
                self.stop()
            return False

    def _start_coreaudio(self, device):
        channels = int(device["channels"])
        sample_rate = int(device["sample_rate"])
        required_channels = self._required_channels()
        if channels < required_channels:
            self.last_error = (
                f"Audio device '{device['name']}' has {channels} input channel(s), "
                f"but stem map requires at least {required_channels} channels"
            )
            LOG.warning("%s", self.last_error)
            return False
        if sample_rate <= 0:
            self.last_error = f"Audio device '{device['name']}' reported invalid sample rate: {sample_rate}"
            LOG.warning("%s", self.last_error)
            return False

        helper = self._get_capture_helper()
        capture_cmd = [
            helper,
            "--device-uid", str(device["uid"]),
            "--expected-channels", str(channels),
            "--expected-sample-rate", str(sample_rate),
            "--buffer-seconds", f"{self.buffer_seconds:g}",
        ]
        self.capture_process = subprocess.Popen(
            capture_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.process = subprocess.Popen(
                [self.ffmpeg, "-hide_banner", "-nostats", "-n",
                 "-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", "pipe:0",
                 *self._output_args()],
                stdin=self.capture_process.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        finally:
            # Close parent's reference to the read end so EOF/EPIPE propagate cleanly.
            if self.capture_process.stdout is not None:
                self.capture_process.stdout.close()

        self.capture_thread = threading.Thread(
            target=self._read_capture_stderr, name="rodecaster-coreaudio-capture", daemon=True
        )
        self.capture_thread.start()
        self.thread = threading.Thread(
            target=self._read_stderr, name="rodecaster-audio-backup", daemon=True
        )
        self.thread.start()

        if not self._capture_ready.wait(timeout=10):
            self.last_error = self.last_error or "CoreAudio capture did not become ready within 10 seconds"
            self.stop()
            return False
        if self.process_crashed or self.capture_process.poll() is not None:
            self.stop()
            return False
        if not self._ready.wait(timeout=5):
            self.last_error = self.last_error or "FFmpeg did not confirm audio output within 5 seconds"
            self.stop()
            return False
        with self._lock:
            if self._started_monotonic is None:
                self._started_monotonic = time.monotonic()
        return (
            not self.process_crashed
            and self.capture_process.poll() is None
            and self.process.poll() is None
        )

    def _start_avfoundation(self, index):
        self._capture_ready.set()
        self.process = subprocess.Popen(
            [self.ffmpeg, "-hide_banner", "-nostats", "-n", "-f", "avfoundation",
             "-i", f":{index}", *self._output_args()],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self.thread = threading.Thread(target=self._read_stderr, name="rodecaster-audio-backup", daemon=True)
        self.thread.start()
        if not self._ready.wait(timeout=5):
            self.last_error = "FFmpeg did not confirm audio output within 5 seconds"
            self.stop()
            return False
        with self._lock:
            if self._started_monotonic is None:
                self._started_monotonic = time.monotonic()
        return not self.process_crashed and self.process.poll() is None

    def _output_args(self):
        pcm = ["-vn", "-ar", "48000", "-c:a", "pcm_s24le", "-rf64", "auto"]
        silence = f"silencedetect=noise={self.silence_db:g}dB:d={self.silence_seconds:g}"
        if not self.split_stems:
            return [*pcm, "-af", silence, self.file_path]

        branches = list(self._stem_paths)
        inputs = [f"[a{index}]" for index in range(len(branches))]
        filters = [f"[0:a]asplit={len(branches)}{''.join(inputs)}"]
        outputs = []
        for source, name in zip(inputs, branches):
            monitor = f",{silence}" if name == "main_mix" else ""
            filters.append(f"{source}{self.stem_map[name]}{monitor}[{name}]")
            outputs.extend(["-map", f"[{name}]", *pcm, self._stem_paths[name]])
        return ["-filter_complex", ";".join(filters), *outputs]

    @staticmethod
    def _wav_size(path):
        try:
            return Path(path).stat().st_size if path else 0
        except OSError:
            return 0

    def _wav_duration(self, path):
        return wav_duration_seconds(path, ffprobe_path=self.ffprobe)

    def _stem_status(self, *, check_duration=False, min_duration_sec=None):
        stems = {}
        for name, path in self._stem_paths.items():
            size = self._wav_size(path)
            raw_duration = self._wav_duration(path) if (check_duration and size > 44) else None
            duration_sec = round(raw_duration, 3) if raw_duration is not None else None
            ok = size > 44
            if check_duration and ok:
                if duration_sec is None or duration_sec <= 0:
                    ok = False
                elif min_duration_sec is not None and duration_sec < min_duration_sec:
                    ok = False
            entry = {"file_path": path, "bytes": size, "ok": ok}
            if check_duration:
                entry["duration_sec"] = duration_sec
            stems[name] = entry
        return stems

    def _parse_stderr(self, line):
        match = re.search(r"silence_(start|end):\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)", line)
        if not match:
            return
        kind, seconds = match.groups()
        with self._lock:
            self.silence_alert = kind == "start"
            self.silence_events.append({"event": f"silence_{kind}",
                                        "timestamp": datetime.now(timezone.utc).isoformat(),
                                        "ffmpeg_seconds": float(seconds)})
        if kind == "start":
            LOG.warning("RØDECaster digital silence detected at %ss", seconds)
            self._maybe_reset_coreaudio()

    def _maybe_reset_coreaudio(self):
        if not self.auto_reset_coreaudio or self._stopping.is_set():
            return
        now = time.monotonic()
        if self._last_reset is not None and now - self._last_reset < self.reset_cooldown_seconds:
            return
        self._last_reset = now  # Failed attempts also consume the cooldown.
        LOG.warning("Audio silence watchdog: resetting CoreAudio")
        try:
            result = subprocess.run(["sudo", "-n", "killall", "coreaudiod"],
                                    capture_output=True, text=True, timeout=5, check=False)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "CoreAudio reset failed")
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            LOG.warning("CoreAudio reset failed: %s", exc)

    def _read_capture_stderr(self):
        try:
            for raw_line in self.capture_process.stderr:
                line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
                text = line.strip()
                if not text:
                    continue
                if text.startswith("LEVELS "):
                    try:
                        payload = json.loads(text[7:])
                        if isinstance(payload, dict):
                            self._update_levels(payload)
                    except json.JSONDecodeError:
                        pass
                    continue
                with self._lock:
                    self._capture_stderr_tail.append(text)
                if text.startswith("READY "):
                    with self._lock:
                        if self._started_monotonic is None:
                            self._started_monotonic = time.monotonic()
                    self._capture_ready.set()
                elif text.startswith("STATS "):
                    try:
                        stats = json.loads(text[6:])
                        if isinstance(stats, dict):
                            with self._lock:
                                self._capture_stats = stats
                    except json.JSONDecodeError:
                        pass
                elif text.startswith("WARNING:"):
                    LOG.warning("CoreAudio capture: %s", text)
            code = self.capture_process.wait()
            if not self._stopping.is_set():
                with self._lock:
                    self.process_crashed = True
                    tail = " | ".join(self._capture_stderr_tail)
                    self.last_error = f"CoreAudio capture exited unexpectedly ({code}): {tail}"
                LOG.error("%s", self.last_error)
        except Exception as exc:
            with self._lock:
                self.process_crashed = True
                self.last_error = f"CoreAudio stderr monitor failed: {exc}"
            LOG.exception("CoreAudio stderr monitor failed")
        finally:
            self._capture_ready.set()

    def _read_stderr(self):
        try:
            for line in self.process.stderr:
                with self._lock:
                    self._stderr_tail.append(line.strip())
                if line.startswith(f"Output #{max(0, len(self._stem_paths) - 1)},"):
                    self._ready.set()
                self._parse_stderr(line)
            code = self.process.wait()
            if not self._stopping.is_set():
                with self._lock:
                    self.process_crashed = True
                    self.last_error = self.last_error or (
                        f"FFmpeg exited unexpectedly ({code}): " + " | ".join(self._stderr_tail)
                    )
                LOG.error("%s", self.last_error)
                cap = self.capture_process
                if cap is not None and cap.poll() is None:
                    try:
                        cap.terminate()
                    except OSError:
                        pass
        except Exception as exc:
            with self._lock:
                self.process_crashed = True
                self.last_error = f"Audio stderr monitor failed: {exc}"
            LOG.exception("Audio stderr monitor failed")
        finally:
            self._ready.set()

    def status(self):
        with self._lock:
            ffmpeg_alive = bool(self.process is not None and self.process.poll() is None)
            cap_alive = True if self.capture_process is None else (self.capture_process.poll() is None)
            dropped = int(self._capture_stats.get("dropped_frames", 0) or 0)
            stems = (
                deepcopy(self._stop_result["stem_files"])
                if self._stop_result is not None
                else self._stem_status()
            )
            return {
                "recording": bool(ffmpeg_alive and cap_alive and not self._stopping.is_set()),
                "backend": self.backend,
                "device_found": self.device_found,
                "file_path": self.file_path,
                "stem_files": stems,
                "silence_alert": self.silence_alert,
                "silence_events_count": len(self.silence_events),
                "dropped_frames": dropped,
                "process_crashed": self.process_crashed,
                "last_error": self.last_error,
            }

    def _append_error(self, detail):
        if not detail:
            return
        self.last_error = f"{self.last_error} | {detail}" if self.last_error else detail

    def stop(self):
        if self._stop_result is not None:
            return deepcopy(self._stop_result)
        stop_monotonic = time.monotonic()
        capture_process = self.capture_process
        process = self.process
        if capture_process is not None and capture_process.poll() is not None and not self._stopping.is_set():
            self.process_crashed = True
            self.last_error = self.last_error or f"CoreAudio capture exited unexpectedly ({capture_process.returncode})"
        if process is not None and process.poll() is not None and not self._stopping.is_set():
            self.process_crashed = True
            self.last_error = self.last_error or f"FFmpeg exited unexpectedly ({process.returncode})"
        self._stopping.set()
        try:
            # 1. Stop CoreAudio capture helper first so it drains its ring buffer and sends clean EOF to FFmpeg.
            if capture_process is not None and capture_process.poll() is None:
                try:
                    capture_process.send_signal(signal.SIGTERM)
                except OSError:
                    pass
                try:
                    capture_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    capture_process.kill()
                    capture_process.wait(timeout=5)
                    self._append_error("CoreAudio capture required forced termination; WAV may be incomplete")

            # 2. Wait for FFmpeg to finalize WAV headers (after pipe EOF, or via 'q' in avfoundation mode).
            if process is not None and process.poll() is None:
                if capture_process is None:
                    try:
                        process.stdin.write("q\n")
                        process.stdin.flush()
                    except (OSError, ValueError, AttributeError):
                        process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                        self._append_error("FFmpeg required forced termination; WAV may be incomplete")

            if self.capture_thread is not None:
                self.capture_thread.join(timeout=6)
            if self.thread is not None:
                self.thread.join(timeout=6)
            if capture_process is not None and capture_process.returncode not in (None, 0) and not self.last_error:
                self.last_error = f"CoreAudio capture exited with status {capture_process.returncode}"
            if process is not None and process.returncode not in (None, 0, 255) and not self.last_error:
                self.last_error = f"FFmpeg exited with status {process.returncode}"
        except Exception as exc:
            self._append_error(str(exc))
        finally:
            if capture_process is not None:
                stderr = capture_process.stderr
                if stderr is not None and not (self.capture_thread and self.capture_thread.is_alive()):
                    try:
                        stderr.close()
                    except OSError:
                        pass
            if process is not None:
                for stream in (process.stdin, process.stderr):
                    if stream is not None and not (self.thread and self.thread.is_alive() and stream is process.stderr):
                        try:
                            stream.close()
                        except OSError:
                            pass

        with self._lock:
            self._monitor_last_attempt = None
            expected_duration = (
                max(0.0, stop_monotonic - self._started_monotonic)
                if self._started_monotonic is not None else None
            )
            min_duration = None
            if expected_duration is not None and expected_duration >= self.min_check_duration_seconds:
                allowed_shortfall = (
                    self.duration_tolerance_seconds + expected_duration * self.duration_tolerance_ratio
                )
                min_duration = max(0.0, expected_duration - allowed_shortfall)

            dropped_frames = int(self._capture_stats.get("dropped_frames", 0) or 0)
            if dropped_frames > 0:
                sr = float(self._capture_stats.get("sample_rate") or 48000)
                self._append_error(
                    f"CoreAudio capture dropped {dropped_frames} frames ({dropped_frames / sr:.2f}s)"
                )

            stems = self._stem_status(check_duration=True, min_duration_sec=min_duration)
            if stems:
                size = stems["main_mix"]["bytes"]
                main_duration = stems["main_mix"].get("duration_sec")
                missing = [name for name, stem in stems.items() if stem["bytes"] <= 44]
                unreadable = [
                    name for name, stem in stems.items()
                    if stem["bytes"] > 44 and (stem.get("duration_sec") is None or stem["duration_sec"] <= 0)
                ]
                short = [
                    (name, stem["duration_sec"]) for name, stem in stems.items()
                    if stem["bytes"] > 44 and stem.get("duration_sec") is not None
                    and min_duration is not None and stem["duration_sec"] < min_duration
                ]
                if missing:
                    self._append_error(
                        "Audio stem WAVs missing or contain no samples (<= 44 bytes): " + ", ".join(missing)
                    )
                if unreadable:
                    self._append_error(
                        "Audio stem WAVs have unreadable or empty duration: " + ", ".join(unreadable)
                    )
                if short:
                    summary = ", ".join(
                        f"{name}={dur:.2f}s (missing {expected_duration - dur:.2f}s)"
                        for name, dur in short
                    )
                    self._append_error(
                        f"Audio stem WAV duration incomplete vs expected {expected_duration:.2f}s: {summary}"
                    )
                all_files_ok = all(stem["ok"] for stem in stems.values())
            else:
                size = self._wav_size(self.file_path)
                main_duration = self._wav_duration(self.file_path) if size > 44 else None
                all_files_ok = size > 44
                if size <= 44:
                    self.last_error = self.last_error or "Audio WAV is missing or contains no samples (<= 44 bytes)"
                elif main_duration is None or main_duration <= 0:
                    all_files_ok = False
                    self._append_error("Audio WAV has unreadable or empty duration")
                elif min_duration is not None and main_duration < min_duration:
                    all_files_ok = False
                    self._append_error(
                        f"Audio WAV duration incomplete: {main_duration:.2f}s vs expected "
                        f"{expected_duration:.2f}s (missing {expected_duration - main_duration:.2f}s)"
                    )

            self._stop_result = {
                "ok": bool(
                    all_files_ok
                    and size > 44
                    and dropped_frames == 0
                    and not self.last_error
                    and not self.process_crashed
                ),
                "file_path": self.file_path,
                "bytes": size,
                "duration_sec": round(main_duration, 3) if main_duration is not None else None,
                "expected_duration_sec": round(expected_duration, 3) if expected_duration is not None else None,
                "dropped_frames": dropped_frames,
                "capture_stats": dict(self._capture_stats),
                "stem_files": stems,
                "silence_events": [dict(event) for event in self.silence_events],
                "error": self.last_error,
            }
            return deepcopy(self._stop_result)
