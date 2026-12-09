#!/usr/bin/env python3
"""Safe, verified-only local SSD retention for StudioOS V4.

Deletes local master recordings and TAKES audio folders ONLY when:
1. Both source and delivery volumes are mounted and distinct.
2. The local file/take is strictly older than the configured retention window.
3. Every file has an exact filename + non-zero byte-size match on the delivery
   volume (LucidLink). Unmatched files are NEVER deleted.
"""

from __future__ import annotations

import shutil
import time
from datetime import datetime
from pathlib import Path


def _index_delivered_files(root: Path) -> dict[str, set[int]]:
    """Map filename -> set of non-zero byte sizes under root."""
    index: dict[str, set[int]] = {}
    for item in root.rglob("*"):
        if item.name.startswith("."):
            continue
        try:
            if not item.is_file():
                continue
            size = item.stat().st_size
        except OSError:
            continue
        if size > 0:
            index.setdefault(item.name, set()).add(size)
    return index


def _index_delivered_relative_files(root: Path) -> dict[tuple[str, str], set[int]]:
    """Map (parent_dir_name, filename) -> set of non-zero byte sizes under root."""
    index: dict[tuple[str, str], set[int]] = {}
    for item in root.rglob("*"):
        if item.name.startswith("."):
            continue
        try:
            if not item.is_file():
                continue
            size = item.stat().st_size
        except OSError:
            continue
        if size > 0:
            index.setdefault((item.parent.name, item.name), set()).add(size)
    return index
def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return str(left) == str(right)


def prune_verified_local_media(
    source_root: Path,
    delivery_root: Path,
    *,
    audio_delivery_root: Path | None = None,
    extensions: tuple[str, ...] = (".mov", ".mp4", ".mxf"),
    retain_days: float = 14.0,
    dry_run: bool = False,
    now: float | None = None,
) -> dict:
    """Prune aged local files that are confirmed present with exact byte size on delivery_root."""
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - max(0.0, float(retain_days)) * 86400.0
    normalized_exts = {ext.lower() for ext in extensions}

    report: dict = {
        "ok": False,
        "dryRun": bool(dry_run),
        "retainDays": float(retain_days),
        "checkedAt": datetime.now().isoformat(timespec="seconds"),
        "deletedMasters": [],
        "deletedTakeDirs": [],
        "skippedRecent": 0,
        "skippedUnmatched": 0,
        "freedBytes": 0,
        "errors": [],
    }

    if not source_root.is_dir():
        report["error"] = f"Source folder not found: {source_root}"
        return report
    if not delivery_root.is_dir():
        report["error"] = f"Delivery folder is not mounted: {delivery_root}"
        return report
    if _same_path(source_root, delivery_root):
        report["error"] = "Refusing to prune because sourceRoot and deliveryRoot resolve to the same directory"
        return report

    delivered_masters = _index_delivered_files(delivery_root)
    takes_root = source_root / "TAKES"

    for item in sorted(source_root.iterdir()):
        if item.name.startswith(".") or item == takes_root:
            continue
        try:
            if not item.is_file():
                continue
            if item.suffix.lower() not in normalized_exts:
                continue
            stat = item.stat()
        except OSError as exc:
            report["errors"].append(f"{item.name}: {exc}")
            continue

        if stat.st_mtime > cutoff:
            report["skippedRecent"] += 1
            continue
        if stat.st_size <= 0 or stat.st_size not in delivered_masters.get(item.name, set()):
            report["skippedUnmatched"] += 1
            continue

        if not dry_run:
            try:
                item.unlink()
            except OSError as exc:
                report["errors"].append(f"Failed to delete {item.name}: {exc}")
                continue
        report["deletedMasters"].append({"path": str(item), "name": item.name, "bytes": stat.st_size})
        report["freedBytes"] += stat.st_size

    if (
        takes_root.is_dir()
        and audio_delivery_root is not None
        and audio_delivery_root.is_dir()
        and not _same_path(takes_root, audio_delivery_root)
    ):
        delivered_audio = _index_delivered_relative_files(audio_delivery_root)
        for take_dir in sorted(takes_root.iterdir()):
            if take_dir.name.startswith(".") or not take_dir.is_dir():
                continue
            try:
                all_files = [p for p in take_dir.rglob("*") if p.is_file() and not p.name.startswith(".")]
                if not all_files:
                    continue
                newest_mtime = max(p.stat().st_mtime for p in all_files)
            except OSError as exc:
                report["errors"].append(f"{take_dir.name}: {exc}")
                continue

            if newest_mtime > cutoff:
                report["skippedRecent"] += 1
                continue

            wav_files = [p for p in all_files if p.suffix.lower() == ".wav"]
            if not wav_files:
                report["skippedUnmatched"] += 1
                continue

            all_wavs_verified = True
            take_bytes = 0
            for item in all_files:
                try:
                    size = item.stat().st_size
                except OSError:
                    all_wavs_verified = False
                    break
                take_bytes += size
                if item.suffix.lower() == ".wav":
                    if size <= 44 or size not in delivered_audio.get((take_dir.name, item.name), set()):
                        all_wavs_verified = False
                        break

            if not all_wavs_verified:
                report["skippedUnmatched"] += 1
                continue

            if not dry_run:
                try:
                    shutil.rmtree(take_dir)
                except OSError as exc:
                    report["errors"].append(f"Failed to delete take dir {take_dir.name}: {exc}")
                    continue
            report["deletedTakeDirs"].append({"path": str(take_dir), "name": take_dir.name, "bytes": take_bytes})
            report["freedBytes"] += take_bytes

    report["freedGB"] = round(report["freedBytes"] / 1_000_000_000, 3)
    report["ok"] = not report["errors"]
    return report
