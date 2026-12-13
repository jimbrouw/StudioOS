"""Evidence required for a single production take. Never infer a manifest from output."""
from pathlib import Path
import re
import subprocess

from ingest import identity, is_volume_mounted, no_links
from sync_checker import probe_media


STEMS = ("main_mix", "mic1", "mic2", "mic3")


def match_channels(files, job):
    channels = job.get("manifest") or []
    if len(set(channels)) != 3 or len(channels) != 3 or len(files) != 3:
        return {}
    mapping = {}
    for channel in channels:
        paths = (job.get("channelPaths") or {}).get(channel)
        matches = [p for p in files if str(p) in paths] if paths else [
            p for p in files if re.search(r"(?<![A-Za-z0-9])" + re.escape(channel) + r"(?![A-Za-z0-9])", p.stem, re.I)]
        if len(matches) != 1 or (paths and len(paths) != 1):
            return {}
        mapping[channel] = matches[0]
    if len({tuple(identity(p)[:2]) for p in mapping.values()}) != 3:
        return {}
    return mapping


def picture(path, reference):
    info = probe_media(path)
    duration, frames, fps = info["duration_sec"], info.get("frames"), info["video_fps_float"]
    if not all((info["has_video"], duration, frames, fps)):
        return False
    return (abs(frames / fps - duration) <= max(.2, duration * .001)
            and reference - min(duration, frames / fps) <= max(4, reference * .08))


def verdict(job, files, result):
    """Fail closed on absent receipts, invalid streams or changed objects."""
    mapping = match_channels(files, job)
    backup = job.get("audio_backup") or {}
    stems = backup.get("stem_files") or {}
    directory = Path(job.get("local_take_dir") or ".")
    errors = []
    def check(role, path, receipts):
        found = [r for r in receipts if r.get("source") == str(path)]
        if len(found) != 1:
            return False
        r = found[0]
        dest = Path(r["destination"])
        r.update(takeId=job["id"], role=role)
        return (r.get("verified") is True and no_links(path) and no_links(dest)
                and is_volume_mounted(dest) and not path.samefile(dest)
                and r.get("sourceSha256") and r.get("sourceIdentity") == identity(path)
                and r.get("objectIdentity") == identity(dest) and r["bytes"] == dest.stat().st_size)
    ok_audio = backup.get("ok") is True and set(stems) == set(STEMS) and len(result["audioDelivered"]) == 4
    reference = max(0, (job.get("sessionStoppedAt") or 0) - (job.get("sessionStartedAt") or 0))
    seen = set()
    for name in STEMS:
        try:
            stem = stems[name]
            path = Path(stem["file_path"])
            info = probe_media(path)
            key = tuple(identity(path)[:2])
            seconds = info["duration_sec"]
            if (stem.get("ok") is not True or key in seen or path.parent != directory
                    or not re.fullmatch(r"(rodecaster_)?" + name + r"(_[\w-]+)?\.wav", path.name)
                    or info.get("bits") != 24 or info.get("audio_sample_rate") != 48000
                    or info.get("audio_channels") != (2 if name == "main_mix" else 1)
                    or not seconds or (name == "main_mix" and str(path) != backup.get("file_path"))
                    or not check(name, path, result["audioDelivered"])):
                raise ValueError("invalid or unverified stem")
            if name == "main_mix":
                reference = max(reference, seconds)
            if abs(seconds - reference) > max(.25, reference * .001) and name != "main_mix":
                raise ValueError("inconsistent duration")
            seen.add(key)
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
            errors.append(f"{name}: {exc}")
            ok_audio = False
    masters = bool(mapping) and len(result["masters"]) == 3
    proxies = bool(mapping) and len(result["proxiesDelivered"]) == len(result["proxiesCreated"]) == 3
    for channel, path in mapping.items():
        try:
            if not check(channel, path, result["masters"]) or not picture(path, reference):
                masters = False
            proxy, = [Path(r["proxy"]) for r in result["proxiesCreated"]
                      if r["source"] == str(path) and r.get("verified") is True]
            if not check(channel + ".proxy", proxy, result["proxiesDelivered"]) or not picture(proxy, reference):
                proxies = False
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            errors.append(f"{channel}: {exc}")
            masters = proxies = False
    sync = result.get("sync_check") or {}
    sync_ok = sync.get("ok") is True and all((sync.get("offsets") or {}).get(str(p), {}).get("status") == "ok"
                                            for p in files)
    gates = {"requiredRecorders": not job.get("partial"), "masters": masters, "proxies": proxies, "stems": ok_audio, "sync": sync_ok,
             "recovery": (result.get("recovery") or {}).get("state") != "attention"}
    errors.extend(k for k, v in gates.items() if not v)
    result["verificationErrors"] = errors
    return masters, proxies, ok_audio, "attention" if errors else "complete"
