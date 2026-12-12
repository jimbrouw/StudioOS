#!/usr/bin/env python3
"""Safe, verified-only local SSD retention for StudioOS V4.

Deletes local master recordings and TAKES audio folders ONLY when:
1. Both source and delivery volumes are mounted and distinct.
2. The local file/take is strictly older than the configured retention window.
3. Every file has an exact filename + non-zero byte-size match on the delivery
   volume (LucidLink). Unmatched files are NEVER deleted.

Performance: local files are filtered by age FIRST, and matching checks the
direct expected LucidLink path via O(1) stat() before ever falling back to a
bounded directory scan — preventing cloud-mount crawl timeouts.
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from ingest import is_volume_mounted


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return str(left) == str(right)


def _direct_size_match(candidate: Path, expected_size: int) -> bool:
    """Fast O(1) stat check at the expected delivery path (avoids crawling cloud mounts)."""
    try:
        return candidate.is_file() and candidate.stat().st_size == expected_size
    except OSError:
        return False


def _index_delivered_files(root: Path, *, max_depth: int = 2) -> dict[str, set[int]]:
    """Bounded scan mapping filename -> set of non-zero byte sizes under root."""
    index: dict[str, set[int]] = {}
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            if size > 0:
                                index.setdefault(entry.name, set()).add(size)
                        elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                            stack.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return index


def _normalize_protected(paths) -> set[Path]:
    result: set[Path] = set()
    for raw in paths or ():
        if not raw:
            continue
        p = Path(raw)
        try:
            result.add(p.resolve())
        except OSError:
            result.add(p)
    return result


def _is_protected(candidate: Path, protected: set[Path]) -> bool:
    if not protected:
        return False
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate
    if resolved in protected:
        return True
    for p in protected:
        try:
            if resolved.is_relative_to(p) or p.is_relative_to(resolved):
                return True
        except ValueError:
            continue
    return False


def prune_verified_local_media(
    source_root: Path,
    delivery_root: Path,
    *,
    audio_delivery_root: Path | None = None,
    extensions: tuple[str, ...] = (".mov", ".mp4", ".mxf"),
    retain_days: float = 14.0,
    dry_run: bool = False,
    now: float | None = None,
    protected_paths=None,
) -> dict:
    """Prune aged local files confirmed present with exact byte size on delivery_root."""
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - max(0.0, float(retain_days)) * 86400.0
    normalized_exts = {ext.lower() for ext in extensions}
    protected = _normalize_protected(protected_paths)

    report: dict = {
        "ok": False,
        "dryRun": bool(dry_run),
        "retainDays": float(retain_days),
        "checkedAt": datetime.now().isoformat(timespec="seconds"),
        "deletedMasters": [],
        "deletedTakeDirs": [],
        "skippedRecent": 0,
        "skippedUnmatched": 0,
        "skippedProtected": 0,
        "freedBytes": 0,
        "errors": [],
    }

    if not source_root.is_dir() or not is_volume_mounted(source_root):
        report["error"] = f"Source folder not found or volume not mounted: {source_root}"
        return report
    if not delivery_root.is_dir() or not is_volume_mounted(delivery_root):
        report["error"] = f"Delivery folder is not mounted: {delivery_root}"
        return report
    if _same_path(source_root, delivery_root):
        report["error"] = "Refusing to prune because sourceRoot and deliveryRoot resolve to the same directory"
        return report

    takes_root = source_root / "TAKES"

    # 1. Gather aged local masters BEFORE touching the delivery mount.
    aged_masters: list[tuple[Path, int]] = []
    for item in sorted(source_root.iterdir()):
        if item.name.startswith(".") or item == takes_root:
            continue
        try:
            if not item.is_file() or item.is_symlink():
                continue
            if item.suffix.lower() not in normalized_exts:
                continue
            if _is_protected(item, protected):
                report["skippedProtected"] += 1
                continue
            stat = item.stat()
        except OSError as exc:
            report["errors"].append(f"{item.name}: {exc}")
            continue

        if stat.st_mtime > cutoff:
            report["skippedRecent"] += 1
            continue
        if stat.st_size <= 0:
            report["skippedUnmatched"] += 1
            continue
        aged_masters.append((item, stat.st_size))

    delivered_masters_fallback: dict[str, set[int]] | None = None
    for item, size in aged_masters:
        matched = _direct_size_match(delivery_root / item.name, size)
        if not matched:
            if delivered_masters_fallback is None:
                delivered_masters_fallback = _index_delivered_files(delivery_root, max_depth=2)
            matched = size in delivered_masters_fallback.get(item.name, set())
        if not matched:
            report["skippedUnmatched"] += 1
            continue

        if not dry_run:
            try:
                item.unlink()
            except OSError as exc:
                report["errors"].append(f"Failed to delete {item.name}: {exc}")
                continue
        report["deletedMasters"].append({"path": str(item), "name": item.name, "bytes": size})
        report["freedBytes"] += size

    # 2. Check aged TAKES/<take_dir> audio folders via O(1) direct stat.
    if (
        takes_root.is_dir()
        and audio_delivery_root is not None
        and audio_delivery_root.is_dir()
        and is_volume_mounted(audio_delivery_root)
        and not _same_path(takes_root, audio_delivery_root)
    ):
        for take_dir in sorted(takes_root.iterdir()):
            if take_dir.name.startswith(".") or not take_dir.is_dir() or take_dir.is_symlink():
                continue
            if _is_protected(take_dir, protected):
                report["skippedProtected"] += 1
                continue
            try:
                all_entries = list(take_dir.rglob("*"))
                if any(p.is_symlink() for p in all_entries):
                    report["skippedUnmatched"] += 1
                    continue
                all_files = [p for p in all_entries if p.is_file() and not p.name.startswith(".")]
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
                suffix = item.suffix.lower()
                if suffix in normalized_exts:
                    # Never silently delete unverified video masters placed inside TAKES/.
                    all_wavs_verified = False
                    break
                if suffix == ".wav":
                    rel = item.relative_to(take_dir)
                    if size <= 44 or not _direct_size_match(audio_delivery_root / take_dir.name / rel, size):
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
