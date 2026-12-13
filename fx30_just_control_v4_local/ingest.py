#!/usr/bin/env python3
"""Stable-file discovery and verified copy for Just In Mac Lite NDI recordings."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import uuid
import sys
import os
import shutil
import subprocess
import signal
import threading
import time
from pathlib import Path
from typing import Callable


class OperationCancelled(RuntimeError):
    """Raised after a user requests cancellation of post-record work."""


ProgressCallback = Callable[[dict], None]


def _check_cancel(cancel_event=None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelled("Post-record processing cancelled by user")


def sha256(path: Path, *, cancel_event=None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            _check_cancel(cancel_event)
            digest.update(block)
    return digest.hexdigest()


def movie_files(root: Path, extensions: set[str]) -> list[Path]:
    if not root.is_dir():
        return []
    root_resolved = root.resolve()
    takes_resolved = (root / "TAKES").resolve()
    results: list[tuple[float, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        # Prune TAKES directory immediately so os.walk never traverses hundreds
        # of audio take subdirectories (B2 invariant + >100x scan speedup).
        if current.resolve() == root_resolved:
            dirnames[:] = [d for d in dirnames if d != "TAKES" and not d.startswith(".")]
        else:
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for filename in filenames:
            if filename.startswith("."):
                continue
            item = current / filename
            if item.suffix.lower() not in extensions:
                continue
            try:
                if item.resolve().is_relative_to(takes_resolved):
                    continue
                mtime = item.stat().st_mtime
            except OSError:
                continue
            results.append((mtime, item))
    results.sort(key=lambda pair: pair[0])
    return [item for _, item in results]


def stable_files(
    root: Path,
    extensions: set[str],
    *,
    not_before: float | None = None,
    stable_seconds: float = 3.0,
    settle_timeout_seconds: float = 30.0,
) -> list[Path]:
    deadline = time.monotonic() + settle_timeout_seconds
    while True:
        files = [item for item in movie_files(root, extensions) if not_before is None or item.stat().st_mtime >= not_before]
        if files:
            before = {item: item.stat().st_size for item in files}
            time.sleep(stable_seconds)
            after = {item: item.stat().st_size for item in files if item.exists()}
            if before == after and all(size > 0 for size in after.values()):
                return files
        if time.monotonic() >= deadline:
            return []
        time.sleep(0.5)


def stable_paths(
    files: list[Path],
    *,
    stable_seconds: float = 3.0,
    settle_timeout_seconds: float = 30.0,
    cancel_event=None,
) -> list[Path]:
    """Wait for a fixed session snapshot to finish writing."""
    # Keep the exact recorder-provided paths even if Just In has not published
    # them into the directory yet. Dropping an absent path here turns a normal
    # finalisation delay into a false "no files" failure.
    files = list(dict.fromkeys(files))
    deadline = time.monotonic() + settle_timeout_seconds
    while files:
        _check_cancel(cancel_event)
        before = {item: item.stat().st_size for item in files if item.exists()}
        wait_until = time.monotonic() + stable_seconds
        while time.monotonic() < wait_until:
            _check_cancel(cancel_event)
            time.sleep(min(0.2, max(0, wait_until - time.monotonic())))
        after = {item: item.stat().st_size for item in files if item.exists()}
        if before == after and len(after) == len(files) and all(size > 0 for size in after.values()):
            return files
        if time.monotonic() >= deadline:
            return []
        time.sleep(0.5)
    return []


CLOUD_READBACK_HASH_LIMIT_BYTES = 256 * 1024 * 1024


def volume_mount_root(path: Path) -> Path | None:
    """Return `/Volumes/<name>` if path targets a macOS external/cloud volume, else None."""
    try:
        expanded = Path(path).expanduser()
    except RuntimeError:
        expanded = Path(path)
    normalized = Path(os.path.normpath(str(expanded)))
    parts = normalized.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes" and parts[2] not in {"", ".", ".."}:
        return Path("/") / "Volumes" / parts[2]
    if parts == ("/", "Volumes"):
        return Path("/Volumes")
    try:
        resolved = expanded.resolve()
        rparts = resolved.parts
        if len(rparts) >= 3 and rparts[0] == "/" and rparts[1] == "Volumes" and rparts[2] not in {"", ".", ".."}:
            return Path("/") / "Volumes" / rparts[2]
        if rparts == ("/", "Volumes"):
            return Path("/Volumes")
    except OSError:
        pass
    return None


def is_volume_mounted(path: Path) -> bool:
    """True if path is not under /Volumes/<name>, or its /Volumes/<name> volume is genuinely mounted.

    Prevents a stale directory under /Volumes/specialized2026 (left behind after a power cut
    or LucidLink unmount) from passing `.is_dir()` checks or accepting gigabytes of writes
    onto the local macOS boot disk (I9 / B14).
    """
    mount_root = volume_mount_root(path)
    if mount_root is None:
        return True
    if mount_root == Path("/Volumes"):
        return False
    try:
        if os.path.ismount(mount_root):
            return True
        if mount_root.is_symlink():
            resolved = mount_root.resolve()
            return resolved != mount_root and os.path.ismount(resolved)
    except OSError:
        return False
    return False


def _is_external_or_cloud_volume(path: Path) -> bool:
    return volume_mount_root(path) is not None


def identity(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def no_links(path):
    return ".." not in path.parts and not any(p.is_symlink() for p in (path, *path.parents))


def publish(source, target):
    """Atomic no-clobber publication on macOS. Fail closed on unsupported volumes."""
    if sys.platform == "darwin":
        import ctypes
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        if rename(os.fsencode(source), os.fsencode(target), 4):  # RENAME_EXCL
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(target))
    else:
        os.link(source, target)
        source.unlink()


def copy_verified(
    files: list[Path],
    source_root: Path,
    destination_root: Path,
    *,
    cancel_event=None,
    progress: ProgressCallback | None = None,
    verify_readback: bool | None = None,
    cloud_readback_limit_bytes: int = CLOUD_READBACK_HASH_LIMIT_BYTES,
) -> list[dict]:
    if not is_volume_mounted(destination_root):
        raise OSError(
            f"Destination volume is not mounted: {volume_mount_root(destination_root) or destination_root}"
        )
    if not no_links(destination_root):
        raise OSError("Unsafe destination path")
    destination_root.mkdir(parents=True, exist_ok=True)
    receipts: list[dict] = []
    total_bytes = sum(source.stat().st_size for source in files)
    completed_bytes = 0
    dest_is_volume = _is_external_or_cloud_volume(destination_root)
    for index, source in enumerate(files):
        _check_cancel(cancel_event)
        if not is_volume_mounted(destination_root):
            raise OSError(
                f"Destination volume is not mounted: {volume_mount_root(destination_root) or destination_root}"
            )
        relative = source.relative_to(source_root)
        destination = destination_root / relative
        if not no_links(source) or not no_links(destination) or not source.is_file():
            raise OSError("Unsafe copy path")
        start_id = identity(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_bytes = source.stat().st_size
        use_readback = (
            bool(verify_readback)
            if verify_readback is not None
            else not (dest_is_volume and source_bytes > cloud_readback_limit_bytes)
        )
        update = {
            "currentFile": source.name,
            "completedFiles": index,
            "totalFiles": len(files),
            "bytesCopied": completed_bytes,
            "bytesTotal": total_bytes,
        }
        if progress:
            progress(update)
        _check_cancel(cancel_event)
        if not source_bytes:
            raise OSError("Empty source")
        if destination.exists():
            current = identity(destination)
            if (not use_readback or source.samefile(destination) or current[2] != source_bytes):
                raise FileExistsError(f"Unverified destination collision: {destination}")
            digest = sha256(source, cancel_event=cancel_event)
            if (sha256(destination, cancel_event=cancel_event) != digest or identity(source) != start_id
                    or current != identity(destination)):
                raise FileExistsError(f"Changed or unrelated object: {destination}")
            receipts.append(dict(source=str(source), destination=str(destination), bytes=source_bytes,
                                 skipped=True, verified=True, verification="sha256",
                                 sourceSha256=digest, sourceIdentity=start_id, objectIdentity=current))
            completed_bytes += source_bytes
            continue
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.partial")
        source_digest = hashlib.sha256()
        bytes_written = 0
        try:
            with source.open("rb") as source_handle, temporary.open("xb") as destination_handle:
                while True:
                    _check_cancel(cancel_event)
                    block = source_handle.read(4 * 1024 * 1024)
                    if not block:
                        break
                    source_digest.update(block)
                    if destination_handle.write(block) != len(block):
                        raise IOError("Short write")
                    bytes_written += len(block)
                    if progress:
                        progress({**update, "bytesCopied": completed_bytes + bytes_written})
                destination_handle.flush()
                os.fsync(destination_handle.fileno())
            shutil.copystat(source, temporary)
            _check_cancel(cancel_event)
            temp_size = temporary.stat().st_size
            if use_readback and source_digest is not None:
                verified = (
                    temp_size == source_bytes
                    and bytes_written == source_bytes
                    and sha256(temporary, cancel_event=cancel_event) == source_digest.hexdigest()
                )
                verification_kind = "sha256"
            else:
                verified = temp_size == source_bytes and bytes_written == source_bytes
                verification_kind = "size-fsync-cloud"
            if not verified:
                raise IOError(f"Verified copy failed for {source}")
            _check_cancel(cancel_event)
            if identity(source) != start_id or not is_volume_mounted(destination_root) or not no_links(destination):
                raise IOError("Source or destination changed during transfer")
            written = identity(temporary)
            publish(temporary, destination)
            if identity(destination)[:4] != written[:4]:
                raise IOError("Published file changed")
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        receipt = {
            "source": str(source),
            "destination": str(destination),
            "bytes": source_bytes,
            "skipped": False,
            "verified": True,
            "verification": verification_kind,
            "sourceIdentity": start_id, "objectIdentity": identity(destination),
        }
        if source_digest is not None:
            receipt["sourceSha256"] = source_digest.hexdigest()
        receipts.append(receipt)
        completed_bytes += source_bytes
        if progress:
            progress(
                {
                    "currentFile": source.name,
                    "completedFiles": index + 1,
                    "totalFiles": len(files),
                    "bytesCopied": completed_bytes,
                    "bytesTotal": total_bytes,
                }
            )
    return receipts


def _media_duration(path: Path, ffprobe_path: str) -> float | None:
    if not path.is_file() or path.stat().st_size == 0:
        return None
    import json as _json

    result = subprocess.run(
        [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True, timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        parsed = _json.loads(result.stdout or "{}")
    except ValueError:
        return None
    for stream in parsed.get("streams") or []:
        try:
            value = float(stream.get("duration"))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    try:
        value = float((parsed.get("format") or {}).get("duration"))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _valid_media(path: Path, ffprobe_path: str) -> bool:
    return _media_duration(path, ffprobe_path) is not None


def _proxy_audio_filter_args(audio_offset_ms: float, duration_sec: float | None = None) -> list[str]:
    """Build FFmpeg audio shift args for proxy scratch audio without changing video/container duration."""
    offset = float(audio_offset_ms or 0.0)
    if abs(offset) < 0.5:
        return []
    if offset < 0:
        trim_sec = abs(offset) / 1000.0
        if duration_sec is not None and duration_sec > 0:
            return [
                "-af",
                f"atrim=start={trim_sec:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={duration_sec:.6f},atrim=end={duration_sec:.6f}",
            ]
        return ["-af", f"atrim=start={trim_sec:.6f},asetpts=PTS-STARTPTS,apad", "-shortest"]
    delay_ms = int(round(offset))
    if duration_sec is not None and duration_sec > 0:
        return ["-af", f"adelay={delay_ms}:all=1,atrim=end={duration_sec:.6f}"]
    return ["-af", f"adelay={delay_ms}:all=1", "-shortest"]


class _CombinedCancelEvent:
    """Cancel view that triggers when either external or sibling-failure cancellation is set."""

    def __init__(self, *events):
        self._events = [event for event in events if event is not None]

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)


def _create_one_proxy(
    source: Path,
    source_root: Path,
    proxy_root: Path,
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    height: int,
    video_bitrate: str,
    audio_bitrate: str,
    audio_offset_ms: float = 0.0,
    cancel_event=None,
) -> dict:
    _check_cancel(cancel_event)
    if not is_volume_mounted(proxy_root):
        raise OSError(f"Proxy volume is not mounted: {volume_mount_root(proxy_root) or proxy_root}")
    relative = source.relative_to(source_root)
    destination = proxy_root / relative.parent / f"{source.stem}_PROXY.mp4"
    receipt_path = destination.with_name("." + destination.name + ".source.json")
    if not no_links(source) or not no_links(receipt_path) or not no_links(destination):
        raise OSError("Unsafe proxy path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    origin = {"source": str(source), "identity": identity(source),
              "settings": [height, video_bitrate, audio_bitrate, audio_offset_ms]}
    if destination.exists() or receipt_path.exists():
        try:
            saved = json.loads(receipt_path.read_text())
        except (OSError, ValueError):
            saved = None
        if (destination.is_file() and saved == {**origin, "proxy": identity(destination)}
                and _valid_media(destination, ffprobe_path)):
            return {"source": str(source), "proxy": str(destination), "bytes": destination.stat().st_size,
                    "skipped": True, "verified": True}
        raise FileExistsError(f"Unverified proxy collision: {destination}")

    temporary = destination.with_name(f".{destination.stem}.{uuid.uuid4().hex}.partial.mp4")
    source_duration = _media_duration(source, ffprobe_path) if abs(float(audio_offset_ms or 0.0)) >= 0.5 else None
    common = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-vf",
        f"scale=-2:{height}",
        *_proxy_audio_filter_args(audio_offset_ms, source_duration),
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
    ]
    hardware = common + [
        "-c:v",
        "h264_videotoolbox",
        "-b:v",
        video_bitrate,
        "-maxrate",
        video_bitrate,
        "-bufsize",
        "20M",
        "-tag:v",
        "avc1",
        str(temporary),
    ]
    try:
        result = _run_cancellable(hardware, cancel_event=cancel_event)
        if result.returncode != 0:
            temporary.unlink(missing_ok=True)
            software = common + [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                str(temporary),
            ]
            result = _run_cancellable(software, cancel_event=cancel_event)
        if result.returncode != 0 or not _valid_media(temporary, ffprobe_path):
            error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "unknown ffmpeg error"
            raise RuntimeError(f"Proxy creation failed for {source}: {error}")
        _check_cancel(cancel_event)
        if identity(source) != origin["identity"] or not no_links(destination) or not is_volume_mounted(proxy_root):
            raise OSError("Proxy source or target changed")
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        publish(temporary, destination)
        with receipt_path.open("x") as stream:
            json.dump({**origin, "proxy": identity(destination)}, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {"source": str(source), "proxy": str(destination), "bytes": destination.stat().st_size, "skipped": False, "verified": True}


def create_proxies(
    files: list[Path],
    source_root: Path,
    proxy_root: Path,
    *,
    ffmpeg_path: str = "/opt/homebrew/bin/ffmpeg",
    ffprobe_path: str = "/opt/homebrew/bin/ffprobe",
    height: int = 1080,
    video_bitrate: str = "10M",
    audio_bitrate: str = "192k",
    audio_offset_ms: float = 0.0,
    max_workers: int = 3,
    cancel_event=None,
    progress: ProgressCallback | None = None,
) -> list[dict]:
    """Create edit-friendly H.264 proxies locally (in parallel on multi-camera takes) and verify them."""
    if not is_volume_mounted(proxy_root):
        raise OSError(f"Proxy volume is not mounted: {volume_mount_root(proxy_root) or proxy_root}")
    proxy_root.mkdir(parents=True, exist_ok=True)
    if not files:
        return []

    workers = max(1, min(int(max_workers), len(files)))
    if workers == 1:
        receipts: list[dict] = []
        for index, source in enumerate(files):
            update = {
                "currentFile": source.name,
                "completedFiles": index,
                "totalFiles": len(files),
            }
            if progress:
                progress(update)
            receipt = _create_one_proxy(
                source,
                source_root,
                proxy_root,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
                height=height,
                video_bitrate=video_bitrate,
                audio_bitrate=audio_bitrate,
                audio_offset_ms=audio_offset_ms,
                cancel_event=cancel_event,
            )
            receipts.append(receipt)
            if progress:
                progress({**update, "completedFiles": index + 1})
        return receipts

    abort_event = threading.Event()
    combined_cancel = _CombinedCancelEvent(cancel_event, abort_event)
    progress_lock = threading.Lock()
    completed = 0
    receipts_by_index: list[dict | None] = [None] * len(files)

    if progress:
        progress({
            "currentFile": ", ".join(item.name for item in files[:workers]),
            "completedFiles": 0,
            "totalFiles": len(files),
        })

    def run_one(index: int, source: Path) -> tuple[int, Path, dict]:
        receipt = _create_one_proxy(
            source,
            source_root,
            proxy_root,
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            height=height,
            video_bitrate=video_bitrate,
            audio_bitrate=audio_bitrate,
            audio_offset_ms=audio_offset_ms,
            cancel_event=combined_cancel,
        )
        return index, source, receipt

    first_error: Exception | None = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(run_one, index, source) for index, source in enumerate(files)]
        for future in as_completed(futures):
            try:
                index, source, receipt = future.result()
                receipts_by_index[index] = receipt
                with progress_lock:
                    completed += 1
                    if progress:
                        progress({
                            "currentFile": source.name,
                            "completedFiles": completed,
                            "totalFiles": len(files),
                        })
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                abort_event.set()

    if first_error is not None:
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelled("Post-record processing cancelled by user")
        raise first_error

    return [receipt for receipt in receipts_by_index if receipt is not None]


def _run_cancellable(command: list[str], *, cancel_event=None, stall_seconds=300) -> subprocess.CompletedProcess:
    """Bound both diagnostics to a rolling tail. Only output growth renews the deadline."""
    _check_cancel(cancel_event)
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    def drain(pipe, tail):
        with pipe:
            while chunk := pipe.read1(32768):
                tail.extend(chunk)
                del tail[:-65536]
    tails = [bytearray(), bytearray()]
    threads = [threading.Thread(target=drain, args=(pipe, tail), daemon=True)
               for pipe, tail in zip((child.stdout, child.stderr), tails)]
    for thread in threads:
        thread.start()
    output = Path(command[-1]) if str(command[-1]).endswith(".mp4") else None
    size = 0
    changed = time.monotonic()
    try:
        while child.poll() is None:
            _check_cancel(cancel_event)
            if output and output.is_file() and output.stat().st_size > size:
                size = output.stat().st_size
                changed = time.monotonic()
            if time.monotonic() - changed >= stall_seconds:
                raise TimeoutError("Transcode stopped making progress")
            try:
                child.wait(timeout=.1)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if child.poll() is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(child.pid, sig)
                    child.wait(timeout=1)
                    break
                except ProcessLookupError:
                    child.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    continue
        for thread in threads:
            thread.join(timeout=.5)
    return subprocess.CompletedProcess(command, child.returncode,
                                       *(tail.decode("utf-8", errors="replace") for tail in tails))
