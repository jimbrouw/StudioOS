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
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)

DEFAULT_STEM_MAP = {
    "main_mix": "pan=stereo|c0=c0|c1=c1",
    "mic1": "pan=mono|c0=c2",
    "mic2": "pan=mono|c0=c3",
    "mic3": "pan=mono|c0=c4",
}


class AudioBackupRecorder:
    def __init__(self, device_match="RODECaster Pro II", silence_db=-90,
                 silence_seconds=5, auto_reset_coreaudio=False, reset_cooldown_seconds=300,
                 split_stems=True, stem_map=None):
        self.ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        self.device_match = str(device_match)
        self.silence_db = float(silence_db)
        self.silence_seconds = float(silence_seconds)
        if not self.device_match.strip() or self.silence_seconds <= 0:
            raise ValueError("Audio device match must be nonempty and silence duration positive")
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
        self.process = None
        self.thread = None
        self.device_found = False
        self.file_path = None
        self._stem_paths = {}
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
            self._stem_paths = {}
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
            return not self.process_crashed and self.process.poll() is None
        except Exception as exc:
            self.last_error = str(exc)
            LOG.warning("Audio backup could not start: %s", exc)
            if self.process is not None and self.process.poll() is None:
                self.stop()
            return False

    def _output_args(self):
        pcm = ["-vn", "-ar", "48000", "-c:a", "pcm_s24le"]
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

    def _stem_status(self):
        stems = {}
        for name, path in self._stem_paths.items():
            size = self._wav_size(path)
            stems[name] = {"file_path": path, "bytes": size, "ok": size > 44}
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
                    "stem_files": self._stem_status(),
                    "silence_alert": self.silence_alert, "silence_events_count": len(self.silence_events),
                    "process_crashed": self.process_crashed, "last_error": self.last_error}

    def stop(self):
        if self._stop_result is not None:
            return deepcopy(self._stop_result)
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
        with self._lock:
            stems = self._stem_status()
            size = stems["main_mix"]["bytes"] if stems else self._wav_size(self.file_path)
            missing = [name for name, stem in stems.items() if not stem["ok"]]
            if missing:
                detail = "Audio stem WAVs missing or contain no samples (<= 44 bytes): " + ", ".join(missing)
                self.last_error = f"{self.last_error} | {detail}" if self.last_error else detail
            elif size <= 44:
                self.last_error = self.last_error or "Audio WAV is missing or contains no samples (<= 44 bytes)"
            self._stop_result = {"ok": size > 44 and not self.last_error and not self.process_crashed,
                                 "file_path": self.file_path, "bytes": size, "stem_files": stems,
                                 "silence_events": [dict(event) for event in self.silence_events],
                                 "error": self.last_error}
            return deepcopy(self._stop_result)
