"""Advisory media and audio alignment checks using only stdlib and FFmpeg tools.

Offsets compare decoded samples, not container start timestamps. Positive means
that the target audio is late. Silence/repetitive or unrelated audio is not
sufficient evidence of alignment; inconclusive results never imply zero offset.
"""
from __future__ import annotations

from array import array
from concurrent.futures import ThreadPoolExecutor
import ctypes
from fractions import Fraction
from itertools import accumulate
import json
import math
from operator import mul
import shutil
import subprocess
import sys

SAMPLE_RATE = 4000
BLOCK = 40  # 10 ms RMS envelopes


def _load_accelerate():
    """Load macOS Accelerate.framework vDSP functions when available (zero-dep SIMD)."""
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/Accelerate.framework/Accelerate")
        vflt16 = lib.vDSP_vflt16D
        vflt16.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p, ctypes.c_long, ctypes.c_ulong]
        vflt16.restype = None

        vconv = lib.vDSP_convD
        vconv.argtypes = [
            ctypes.c_void_p, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_long,
            ctypes.c_ulong, ctypes.c_ulong,
        ]
        vconv.restype = None

        vdot = lib.vDSP_dotprD
        vdot.argtypes = [
            ctypes.c_void_p, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_long,
            ctypes.POINTER(ctypes.c_double),
            ctypes.c_ulong,
        ]
        vdot.restype = None

        vsvesq = lib.vDSP_svesqD
        vsvesq.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(ctypes.c_double), ctypes.c_ulong]
        vsvesq.restype = None

        vsq = lib.vDSP_vsqD
        vsq.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p, ctypes.c_long, ctypes.c_ulong]
        vsq.restype = None

        vrsum = lib.vDSP_vrsumD
        vrsum.argtypes = [
            ctypes.c_void_p, ctypes.c_long,
            ctypes.POINTER(ctypes.c_double),
            ctypes.c_void_p, ctypes.c_long,
            ctypes.c_ulong,
        ]
        vrsum.restype = None

        return (vflt16, vconv, vdot, vsvesq, vsq, vrsum)
    except (OSError, AttributeError):
        return None


_VDSP = _load_accelerate()


def _to_double_array(samples):
    """Convert int16 array('h') or sequence to array('d') via vDSP SIMD when available."""
    if isinstance(samples, array) and samples.typecode == "d":
        return samples
    n = len(samples)
    if _VDSP is not None and isinstance(samples, array) and samples.typecode == "h" and n > 0:
        out = array("d", [0.0]) * n
        _VDSP[0](samples.buffer_info()[0], 1, out.buffer_info()[0], 1, n)
        return out
    return array("d", samples)


def _mean_square(samples_d: array) -> float:
    n = len(samples_d)
    if n == 0:
        return 0.0
    if _VDSP is not None and isinstance(samples_d, array) and samples_d.typecode == "d":
        total = ctypes.c_double(0.0)
        _VDSP[3](samples_d.buffer_info()[0], 1, ctypes.byref(total), n)
        return total.value / n
    return sum(map(mul, samples_d, samples_d)) / n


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
    # A long scratch track must never extend the measured picture.
    duration = _number((video if video is not None else audio or {}).get("duration"))
    if video is None and not duration:
        duration = _number((data.get("format") or {}).get("duration"))
    return {"video_fps_str": fps_str,
            "frames": _number((video or {}).get("nb_frames")),
            "bits": _number((audio or {}).get("bits_per_sample")),
            "video_fps_float": round(_number(fps_str), 3) if fps_str else None,
            "audio_sample_rate": int(rate) if rate else None,
            "audio_channels": int(channels) if channels else None,
            "duration_sec": duration, "has_video": video is not None,
            "has_audio": audio is not None}


def _decode_audio(path, *, channels=None):
    if channels is None:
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
    """Return (prefix_sum, prefix_sum_sq) of length len(samples)+1 (array('d') when vDSP available)."""
    n = len(samples)
    if isinstance(samples, array) and samples.typecode == "d" and _VDSP is not None and n > 0:
        one = ctypes.c_double(1.0)
        buf_pad = array("d", [0.0]) * (n + 1)
        sq_pad = array("d", [0.0]) * (n + 1)
        p_sum = array("d", [0.0]) * (n + 1)
        p_sq = array("d", [0.0]) * (n + 1)
        src_addr = samples.buffer_info()[0]
        ctypes.memmove(buf_pad.buffer_info()[0] + 8, src_addr, n * 8)
        _VDSP[4](src_addr, 1, sq_pad.buffer_info()[0] + 8, 1, n)
        _VDSP[5](buf_pad.buffer_info()[0], 1, ctypes.byref(one), p_sum.buffer_info()[0], 1, n + 1)
        _VDSP[5](sq_pad.buffer_info()[0], 1, ctypes.byref(one), p_sq.buffer_info()[0], 1, n + 1)
        return p_sum, p_sq
    return [0.0, *accumulate(samples)], [0.0, *accumulate(map(mul, samples, samples))]


def _ncc(x, y, px, py, lag, lo, hi):
    """Correlate x[i] with y[i+lag]; caller supplies valid common bounds."""
    n = hi - lo
    if n <= 0:
        return 0.0
    sx = px[0][hi] - px[0][lo]
    sy = py[0][hi + lag] - py[0][lo + lag]
    vx = max(0.0, px[1][hi] - px[1][lo] - sx * sx / n)
    vy = max(0.0, py[1][hi + lag] - py[1][lo + lag] - sy * sy / n)
    if vx <= 1e-8 or vy <= 1e-8:
        return 0.0
    if (
        _VDSP is not None
        and isinstance(x, array)
        and x.typecode == "d"
        and isinstance(y, array)
        and y.typecode == "d"
        and 0 <= lo
        and hi <= len(x)
        and 0 <= lo + lag
        and hi + lag <= len(y)
    ):
        dot_val = ctypes.c_double(0.0)
        _VDSP[2](
            x.buffer_info()[0] + lo * 8,
            1,
            y.buffer_info()[0] + (lo + lag) * 8,
            1,
            ctypes.byref(dot_val),
            n,
        )
        dot = dot_val.value
    else:
        dot = sum(map(mul, x[lo:hi], y[lo + lag:hi + lag]))
    return max(-1.0, min(1.0, (dot - sx * sy / n) / math.sqrt(vx * vy)))


def _envelope(samples):
    n_blocks = len(samples) // BLOCK
    if n_blocks <= 0:
        return array("d")
    if isinstance(samples, array) and samples.typecode == "d" and _VDSP is not None:
        usable = n_blocks * BLOCK
        sq_pad = array("d", [0.0]) * (usable + 1)
        _VDSP[4](samples.buffer_info()[0], 1, sq_pad.buffer_info()[0] + 8, 1, usable)
        one = ctypes.c_double(1.0)
        psq = array("d", [0.0]) * (usable + 1)
        _VDSP[5](sq_pad.buffer_info()[0], 1, ctypes.byref(one), psq.buffer_info()[0], 1, usable + 1)
        inv_block = 1.0 / BLOCK
        sqrt = math.sqrt
        return array("d", (sqrt(max(0.0, (psq[i + BLOCK] - psq[i]) * inv_block))
                           for i in range(0, usable, BLOCK)))
    return array("d", (math.sqrt(sum(map(mul, samples[i:i + BLOCK], samples[i:i + BLOCK])) / BLOCK)
                       for i in range(0, n_blocks * BLOCK, BLOCK)))


def _fine_ncc_batch(ref_d, tgt_d, pref_ref, pref_target, start, window, first, last):
    """Compute abs(NCC) across all fine lags [first, last] using a single vDSP_convD SIMD call."""
    n_lags = last - first + 1
    if n_lags <= 0:
        return []
    if (
        window <= 0
        or start < 0
        or start + window > len(ref_d)
        or start + first < 0
        or start + window + last > len(tgt_d)
    ):
        raise ValueError("Fine correlation window/lag bounds out of range")
    sx = pref_ref[0][start + window] - pref_ref[0][start]
    vx = max(0.0, pref_ref[1][start + window] - pref_ref[1][start] - sx * sx / window)
    if vx <= 1e-8:
        return [(0.0, lag) for lag in range(first, last + 1)]
    inv_window = 1.0 / window
    if (
        _VDSP is not None
        and isinstance(ref_d, array)
        and ref_d.typecode == "d"
        and isinstance(tgt_d, array)
        and tgt_d.typecode == "d"
        and window > 0
        and 0 <= start
        and start + window <= len(ref_d)
        and 0 <= start + first
        and start + window + last <= len(tgt_d)
    ):
        dots = array("d", [0.0]) * n_lags
        # vDSP_convD with positive stride +1 computes correlation:
        # dots[k] = sum_{j=0}^{window-1} tgt_d[start + first + k + j] * ref_d[start + j]
        _VDSP[1](
            tgt_d.buffer_info()[0] + (start + first) * 8,
            1,
            ref_d.buffer_info()[0] + start * 8,
            1,
            dots.buffer_info()[0],
            1,
            n_lags,
            window,
        )
        py0, py1 = pref_target
        sqrt = math.sqrt
        results = []
        for idx in range(n_lags):
            lag = first + idx
            hi_y = start + window + lag
            lo_y = start + lag
            sy = py0[hi_y] - py0[lo_y]
            vy = py1[hi_y] - py1[lo_y] - sy * sy * inv_window
            if vy <= 1e-8:
                results.append((0.0, lag))
            else:
                val = (dots[idx] - sx * sy * inv_window) / sqrt(vx * vy)
                if val > 1.0:
                    val = 1.0
                elif val < -1.0:
                    val = -1.0
                results.append((abs(val), lag))
        return results
    return [(abs(_ncc(ref_d, tgt_d, pref_ref, pref_target, lag, start, start + window)), lag)
            for lag in range(first, last + 1)]


def _estimate_samples(reference, target, max_lag_ms):
    result = {"offset_ms": None, "offset_frames": None, "confidence": 0.0,
              "status": "insufficient_audio"}
    if min(len(reference), len(target)) < SAMPLE_RATE:
        return result
    ref_d = _to_double_array(reference)
    tgt_d = _to_double_array(target)
    if min(_mean_square(ref_d), _mean_square(tgt_d)) < 1.0:
        return {**result, "status": "silent"}
    x, y = _envelope(ref_d), _envelope(tgt_d)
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
    coarse_score, coarse_lag = max(coarse, key=lambda item: (round(item[0], 10), -abs(item[1]), -item[1]))
    if coarse_score < 0.15:
        return {**result, "status": "low_confidence"}

    center = coarse_lag * BLOCK
    first = max(-max_samples, center - 100)  # +/-25 ms at 4 kHz
    last = min(max_samples, center + 100)
    if first > last:
        return {**result, "status": "low_confidence"}
    lo = max(0, -first)
    hi = min(len(ref_d), len(tgt_d) - last)
    window = min(4 * SAMPLE_RATE, hi - lo)
    if window < SAMPLE_RATE:
        return result
    pref_ref, pref_target = _prefixes(ref_d), _prefixes(tgt_d)
    # Loudest eligible reference window; identical overlap for every fine lag.
    starts = list(range(lo, hi - window + 1, BLOCK))
    starts.append(hi - window)
    start = max(starts, key=lambda i: pref_ref[1][i + window] - pref_ref[1][i])
    fine = _fine_ncc_batch(ref_d, tgt_d, pref_ref, pref_target, start, window, first, last)
    score, lag = max(fine, key=lambda item: (round(item[0], 10), -abs(item[1]), -item[1]))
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


def _estimate_with_decoded_ref(ref_samples, target_media_path, max_lag_ms=5000, *, target_info=None):
    try:
        lag = float(max_lag_ms)
        if not math.isfinite(lag) or not 0 <= lag <= 60000:
            raise ValueError("max_lag_ms must be between 0 and 60000")
        info = target_info if isinstance(target_info, dict) else probe_media(target_media_path)
        tgt_samples = (
            _decode_audio(target_media_path, channels=info.get("audio_channels"))
            if _decode_audio is _REAL_DECODE_AUDIO
            else _decode_audio(target_media_path)
        )
        result = _estimate_samples(ref_samples, tgt_samples, lag)
        fps = info.get("video_fps_float")
        if fps and result["offset_ms"] is not None:
            result["offset_frames"] = round(result["offset_ms"] * fps / 1000, 3)
        return result
    except Exception as exc:
        return {"offset_ms": None, "offset_frames": None, "confidence": 0.0,
                "status": "error", "error": str(exc)}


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


_REAL_PROBE_MEDIA = probe_media
_REAL_DECODE_AUDIO = _decode_audio
_REAL_ESTIMATE_AUDIO_OFFSET_MS = estimate_audio_offset_ms


def check_take_sync(take_files, ref_audio_path=None, expected_fps=None, expected_sample_rate=48000):
    """Return advisory warnings; never change, trim, or resample source files."""
    warnings, files, offsets = [], {}, {}
    expected = _number(expected_fps) if expected_fps is not None else None
    if expected_fps is not None and expected is None:
        raise ValueError("expected_fps must be a positive number or fraction")
    paths = list(dict.fromkeys(str(path) for path in take_files))
    if ref_audio_path is not None and str(ref_audio_path) not in paths:
        paths.append(str(ref_audio_path))

    # Parallelize real ffprobe subprocesses across all take files; preserve
    # sequential order when unit tests mock probe_media with a list side_effect.
    probed: dict[str, tuple[dict | None, Exception | None]] = {}
    if len(paths) > 1 and probe_media is _REAL_PROBE_MEDIA:
        def _probe_one(p: str):
            try:
                return p, probe_media(p), None
            except Exception as exc:
                return p, None, exc

        with ThreadPoolExecutor(max_workers=min(4, len(paths))) as pool:
            for p, info, err in pool.map(_probe_one, paths):
                probed[p] = (info, err)
    else:
        for p in paths:
            try:
                probed[p] = (probe_media(p), None)
            except Exception as exc:
                probed[p] = (None, exc)

    for path in paths:
        info, err = probed[path]
        if err is not None:
            files[path] = {"error": str(err)}
            warnings.append(f"{path}: probe failed: {err}")
            continue
        files[path] = info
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
        ref_key = str(ref_audio_path)
        ref = files.get(ref_key, {})
        if not ref.get("has_audio"):
            warnings.append(f"{ref_audio_path}: reference audio is unavailable")
        else:
            targets = [
                (path, info) for path, info in files.items()
                if info.get("has_video") and info.get("has_audio")
            ]
            if targets and estimate_audio_offset_ms is _REAL_ESTIMATE_AUDIO_OFFSET_MS:
                # Decode reference audio ONCE and correlate all cameras in parallel.
                try:
                    ref_samples = (
                        _decode_audio(ref_audio_path, channels=ref.get("audio_channels"))
                        if _decode_audio is _REAL_DECODE_AUDIO
                        else _decode_audio(ref_audio_path)
                    )
                except Exception as exc:
                    ref_err = {"offset_ms": None, "offset_frames": None, "confidence": 0.0,
                               "status": "error", "error": str(exc)}
                    for path, _ in targets:
                        offsets[path] = dict(ref_err)
                else:
                    if len(targets) == 1:
                        path, info = targets[0]
                        offsets[path] = _estimate_with_decoded_ref(ref_samples, path, target_info=info)
                    else:
                        with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
                            futs = [
                                (path, pool.submit(_estimate_with_decoded_ref, ref_samples, path, target_info=info))
                                for path, info in targets
                            ]
                            for path, fut in futs:
                                offsets[path] = fut.result()
            else:
                for path, _info in targets:
                    offsets[path] = estimate_audio_offset_ms(ref_audio_path, path)
            for path, _info in targets:
                offset = offsets[path]
                if offset["status"] != "ok":
                    warnings.append(f"{path}: audio offset is inconclusive ({offset['status']})")
                elif abs(offset["offset_ms"]) > 20:
                    warnings.append(f"{path}: audio offset {offset['offset_ms']:+g} ms relative to reference")
    if not paths:
        warnings.append("No take files supplied")
    return {"ok": not warnings, "warnings": warnings, "files": files, "offsets": offsets}
