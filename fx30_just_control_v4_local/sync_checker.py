"""Advisory media and audio alignment checks using only stdlib and FFmpeg tools.

Offsets compare decoded samples, not container start timestamps. Positive means
that the target audio is late. Silence/repetitive or unrelated audio is not
sufficient evidence of alignment; inconclusive results never imply zero offset.
"""
from __future__ import annotations

from array import array
from fractions import Fraction
import json
import math
import shutil
import subprocess
import sys

SAMPLE_RATE = 4000
BLOCK = 40  # 10 ms RMS envelopes


def _tool(name):
    return shutil.which(name) or f"/opt/homebrew/bin/{name}"


def _number(value):
    try:
        result = float(Fraction(str(value)))
        return result if math.isfinite(result) and result > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def probe_media(file_path):
    completed = subprocess.run(
        [_tool("ffprobe"), "-v", "quiet", "-print_format", "json", "-show_format",
         "-show_streams", str(file_path)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    data = json.loads(completed.stdout)
    streams = data.get("streams") or []
    # Attached cover art is not a video recording.
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fps_str = None
    if video is not None:
        fps_str = next((str(video[key]) for key in ("avg_frame_rate", "r_frame_rate")
                        if _number(video.get(key)) is not None), None)
    rate = _number(audio.get("sample_rate")) if audio is not None else None
    channels = _number(audio.get("channels")) if audio is not None else None
    duration = _number((data.get("format") or {}).get("duration"))
    if duration is None:
        duration = max((_number(s.get("duration")) or 0 for s in streams), default=0) or None
    return {"video_fps_str": fps_str,
            "video_fps_float": round(_number(fps_str), 3) if fps_str else None,
            "audio_sample_rate": int(rate) if rate else None,
            "audio_channels": int(channels) if channels else None,
            "duration_sec": duration, "has_video": video is not None,
            "has_audio": audio is not None}


def _decode_audio(path):
    channels = probe_media(path)["audio_channels"]
    # The RØDECaster multitrack input carries its main stereo mix on channels 1–2.
    if channels and channels > 2:
        mono_options = ["-af", "pan=mono|c0=0.5*c0+0.5*c1"]
    else:
        mono_options = ["-ac", "1"]
    completed = subprocess.run(
        [_tool("ffmpeg"), "-v", "error", "-nostdin", "-i", str(path), "-t", "60",
         "-map", "0:a:0", "-vn", *mono_options, "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
        capture_output=True, timeout=45, check=True,
    )
    samples = array("h")
    samples.frombytes(completed.stdout[:60 * SAMPLE_RATE * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _prefixes(samples):
    sums, squares = [0], [0]
    for value in samples:
        sums.append(sums[-1] + value)
        squares.append(squares[-1] + value * value)
    return sums, squares


def _ncc(x, y, px, py, lag, lo, hi):
    """Correlate x[i] with y[i+lag]; caller supplies valid common bounds."""
    n = hi - lo
    if n <= 0:
        return 0.0
    sx = px[0][hi] - px[0][lo]
    sy = py[0][hi + lag] - py[0][lo + lag]
    vx = max(0, px[1][hi] - px[1][lo] - sx * sx / n)
    vy = max(0, py[1][hi + lag] - py[1][lo + lag] - sy * sy / n)
    if vx <= 1e-8 or vy <= 1e-8:
        return 0.0
    dot = sum(a * b for a, b in zip(x[lo:hi], y[lo + lag:hi + lag]))
    return max(-1.0, min(1.0, (dot - sx * sy / n) / math.sqrt(vx * vy)))


def _envelope(samples):
    return [math.sqrt(sum(v * v for v in samples[i:i + BLOCK]) / BLOCK)
            for i in range(0, len(samples) - BLOCK + 1, BLOCK)]


def _estimate_samples(reference, target, max_lag_ms):
    result = {"offset_ms": None, "offset_frames": None, "confidence": 0.0,
              "status": "insufficient_audio"}
    if min(len(reference), len(target)) < SAMPLE_RATE:
        return result
    if min(sum(v * v for v in reference) / len(reference),
           sum(v * v for v in target) / len(target)) < 1:
        return {**result, "status": "silent"}
    x, y = _envelope(reference), _envelope(target)
    px, py = _prefixes(x), _prefixes(y)
    max_samples = round(max_lag_ms * SAMPLE_RATE / 1000)
    max_blocks = math.ceil(max_samples / BLOCK)
    coarse = []
    for lag in range(-max_blocks, max_blocks + 1):
        lo, hi = max(0, -lag), min(len(x), len(y) - lag)
        if hi - lo >= 100:
            coarse.append((_ncc(x, y, px, py, lag, lo, hi), lag))
    if not coarse:
        return result
    coarse_score, coarse_lag = max(coarse, key=lambda item: item[0])
    if coarse_score < 0.15:
        return {**result, "status": "low_confidence"}

    center = coarse_lag * BLOCK
    first = max(-max_samples, center - 100)  # +/-25 ms at 4 kHz
    last = min(max_samples, center + 100)
    if first > last:
        return {**result, "status": "low_confidence"}
    lo = max(0, -first)
    hi = min(len(reference), len(target) - last)
    window = min(4 * SAMPLE_RATE, hi - lo)
    if window < SAMPLE_RATE:
        return result
    pref_ref, pref_target = _prefixes(reference), _prefixes(target)
    # Loudest eligible reference window; identical overlap for every fine lag.
    starts = list(range(lo, hi - window + 1, BLOCK))
    starts.append(hi - window)
    start = max(starts, key=lambda i: pref_ref[1][i + window] - pref_ref[1][i])
    fine = [(abs(_ncc(reference, target, pref_ref, pref_target, lag, start, start + window)), lag)
            for lag in range(first, last + 1)]
    score, lag = max(fine, key=lambda item: item[0])
    # Competing separated peaks indicate repetitive/ambiguous signals. Nearby
    # samples naturally share a peak and are excluded from this comparison.
    competitor = max((s for s, k in fine if abs(k - lag) > 20), default=0)
    coarse_competitor = max((s for s, k in coarse if abs(k - coarse_lag) > 5), default=0)
    ambiguous = ((score - competitor < 0.05) or
                 (coarse_score - coarse_competitor < 0.02))
    boundary = max_samples > 0 and (abs(lag) == max_samples or
                                    (lag in (first, last) and first != last))
    confident = score >= 0.5 and not ambiguous and not boundary
    return {**result, "offset_ms": round(lag * 1000 / SAMPLE_RATE, 3),
            "confidence": round(score if confident else min(score, 0.49), 3),
            "status": "ok" if confident else "low_confidence"}


def estimate_audio_offset_ms(ref_audio_path, target_media_path, max_lag_ms=5000):
    """Estimate relative decoded-audio delay; frames are None for audio-only files."""
    try:
        lag = float(max_lag_ms)
        if not math.isfinite(lag) or not 0 <= lag <= 60000:
            raise ValueError("max_lag_ms must be between 0 and 60000")
        result = _estimate_samples(_decode_audio(ref_audio_path), _decode_audio(target_media_path), lag)
        fps = probe_media(target_media_path)["video_fps_float"]
        if fps and result["offset_ms"] is not None:
            result["offset_frames"] = round(result["offset_ms"] * fps / 1000, 3)
        return result
    except Exception as exc:
        return {"offset_ms": None, "offset_frames": None, "confidence": 0.0,
                "status": "error", "error": str(exc)}


def check_take_sync(take_files, ref_audio_path=None, expected_fps=None, expected_sample_rate=48000):
    """Return advisory warnings; never change, trim, or resample source files."""
    warnings, files, offsets = [], {}, {}
    expected = _number(expected_fps) if expected_fps is not None else None
    if expected_fps is not None and expected is None:
        raise ValueError("expected_fps must be a positive number or fraction")
    paths = list(dict.fromkeys(str(path) for path in take_files))
    if ref_audio_path is not None and str(ref_audio_path) not in paths:
        paths.append(str(ref_audio_path))
    for path in paths:
        try:
            info = probe_media(path)
            files[path] = info
        except Exception as exc:
            files[path] = {"error": str(exc)}
            warnings.append(f"{path}: probe failed: {exc}")
            continue
        if info["has_audio"] and info["audio_sample_rate"] != expected_sample_rate:
            warnings.append(f"{path}: audio sample rate {info['audio_sample_rate']} Hz; expected {expected_sample_rate} Hz")
        if info["has_video"] and info["video_fps_float"] is None:
            warnings.append(f"{path}: video frame rate is unavailable")
        elif info["has_video"] and expected is not None and abs(info["video_fps_float"] - expected) > 0.001:
            warnings.append(f"{path}: video frame rate {info['video_fps_str']}; expected {expected_fps}")
    fps_values = [info["video_fps_float"] for info in files.values()
                  if info.get("has_video") and info.get("video_fps_float") is not None]
    if fps_values and max(fps_values) - min(fps_values) > 0.001:
        warnings.append("Mismatched video frame rates across take files")
    durations = [info["duration_sec"] for info in files.values() if info.get("duration_sec") is not None]
    if durations and max(durations) - min(durations) > 2.0:
        warnings.append("Duration mismatch across take files exceeds 2.0 seconds")
    if ref_audio_path is not None:
        ref = files.get(str(ref_audio_path), {})
        if not ref.get("has_audio"):
            warnings.append(f"{ref_audio_path}: reference audio is unavailable")
        else:
            for path, info in files.items():
                if info.get("has_video") and info.get("has_audio"):
                    offsets[path] = estimate_audio_offset_ms(ref_audio_path, path)
                    offset = offsets[path]
                    if offset["status"] != "ok":
                        warnings.append(f"{path}: audio offset is inconclusive ({offset['status']})")
                    elif abs(offset["offset_ms"]) > 20:
                        warnings.append(f"{path}: audio offset {offset['offset_ms']:+g} ms relative to reference")
    if not paths:
        warnings.append("No take files supplied")
    return {"ok": not warnings, "warnings": warnings, "files": files, "offsets": offsets}
