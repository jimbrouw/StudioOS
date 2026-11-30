"""Headless AVFoundation WAV backup and digital-silence monitoring (stdlib only)."""
from __future__ import annotations

import logging
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)


class AudioBackupRecorder:
    def __init__(self, device_match="RODECaster Pro II", silence_db=-90,
                 silence_seconds=5, auto_reset_coreaudio=False, reset_cooldown_seconds=300):
        self.ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        self.device_match = str(device_match)
        self.silence_db = float(silence_db)
        self.silence_seconds = float(silence_seconds)
        if not self.device_match.strip() or self.silence_seconds <= 0:
            raise ValueError("Audio device match must be nonempty and silence duration positive")
        self.auto_reset_coreaudio = bool(auto_reset_coreaudio)
        self.reset_cooldown_seconds = max(1, float(reset_cooldown_seconds))
        self._last_reset = None
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self.process = None
        self.thread = None
        self.device_found = False
        self.file_path = None
        self.silence_alert = False
        self.silence_events = []
        self.process_crashed = False
        self.last_error = None
        self._stderr_tail = deque(maxlen=12)
        self._stop_result = None

    def detect_device(self):
        """AVFoundation lists video and audio indices separately; match audio only."""
        try:
            result = subprocess.run(
                [self.ffmpeg, "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                capture_output=True, text=True, timeout=5, check=False,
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
                        # A presence check must not erase a capture failure.
                        if self.process is None:
                            self.last_error = None
                    return int(match[1])
            raise RuntimeError(f"AVFoundation audio device not found: {self.device_match}")
        except Exception as exc:
            with self._lock:
                self.device_found = False
                if self.process is None:
                    self.last_error = str(exc)
            LOG.warning("Audio backup device detection failed: %s", exc)
            return None

    def start(self, local_take_dir):
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("Audio backup is already recording")
        if self.thread is not None and self.thread.is_alive():
            raise RuntimeError("Previous audio backup monitor is still stopping")
        with self._lock:
            self.file_path = None
            self.silence_alert = False
            self.silence_events = []
            self.process_crashed = False
            self.last_error = None
            self._stop_result = None
            self._stderr_tail.clear()
        self.process = None
        self.thread = None
        self._stopping.clear()
        self._ready.clear()
        index = self.detect_device()
        if index is None:
            return False
        try:
            directory = Path(local_take_dir)
            directory.mkdir(parents=True, exist_ok=True)
            self.file_path = str(directory / f"rodecaster_backup_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.wav")
            self.process = subprocess.Popen(
                [self.ffmpeg, "-hide_banner", "-nostats", "-n", "-f", "avfoundation",
                 "-i", f":{index}", "-vn", "-ar", "48000", "-c:a", "pcm_s24le",
                 "-af", f"silencedetect=noise={self.silence_db:g}dB:d={self.silence_seconds:g}",
                 self.file_path],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, bufsize=1,
            )
            self.thread = threading.Thread(target=self._read_stderr, name="rodecaster-audio-backup", daemon=True)
            self.thread.start()
            if not self._ready.wait(timeout=5):
                self.last_error = "FFmpeg did not confirm audio output within 5 seconds"
                self.stop()
                return False
            return not self.process_crashed and self.process.poll() is None
        except Exception as exc:
            self.last_error = str(exc)
            LOG.warning("Audio backup could not start: %s", exc)
            if self.process is not None and self.process.poll() is None:
                self.stop()
            return False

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

    def _read_stderr(self):
        try:
            for line in self.process.stderr:
                with self._lock:
                    self._stderr_tail.append(line.strip())
                if "Output #0" in line:
                    self._ready.set()
                self._parse_stderr(line)
            code = self.process.wait()
            if not self._stopping.is_set():
                with self._lock:
                    self.process_crashed = True
                    self.last_error = f"FFmpeg exited unexpectedly ({code}): " + " | ".join(self._stderr_tail)
                LOG.error("%s", self.last_error)
        except Exception as exc:
            with self._lock:
                self.process_crashed = True
                self.last_error = f"Audio stderr monitor failed: {exc}"
            LOG.exception("Audio stderr monitor failed")
        finally:
            self._ready.set()

    def status(self):
        with self._lock:
            return {"recording": bool(self.process is not None and self.process.poll() is None
                                      and not self._stopping.is_set()),
                    "device_found": self.device_found, "file_path": self.file_path,
                    "silence_alert": self.silence_alert, "silence_events_count": len(self.silence_events),
                    "process_crashed": self.process_crashed, "last_error": self.last_error}

    def stop(self):
        if self._stop_result is not None:
            return dict(self._stop_result)
        process = self.process
        if process is not None and process.poll() is not None and not self._stopping.is_set():
            self.process_crashed = True
            self.last_error = self.last_error or f"FFmpeg exited unexpectedly ({process.returncode})"
        self._stopping.set()
        try:
            if process is not None and process.poll() is None:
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
                        self.last_error = self.last_error or "FFmpeg required forced termination; WAV may be incomplete"
            if self.thread is not None:
                self.thread.join(timeout=6)
            if process is not None and process.returncode not in (None, 0, 255) and not self.last_error:
                self.last_error = f"FFmpeg exited with status {process.returncode}"
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            if process is not None:
                for stream in (process.stdin, process.stderr):
                    if stream is not None and not (self.thread and self.thread.is_alive() and stream is process.stderr):
                        stream.close()
        try:
            size = Path(self.file_path).stat().st_size if self.file_path else 0
        except OSError:
            size = 0
        with self._lock:
            if size <= 44:
                self.last_error = self.last_error or "Audio WAV is missing or contains no samples (<= 44 bytes)"
            self._stop_result = {"ok": size > 44 and not self.last_error and not self.process_crashed,
                                 "file_path": self.file_path, "bytes": size,
                                 "silence_events": [dict(event) for event in self.silence_events],
                                 "error": self.last_error}
            return dict(self._stop_result)
