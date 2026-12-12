"""Retention is advisory until an independent durability verifier is installed."""
import math
from datetime import datetime
from pathlib import Path
import time

from ingest import identity, is_volume_mounted, no_links


def prune_verified_local_media(source_root, delivery_root, *, audio_delivery_root=None,
                               extensions=(".mov", ".mp4", ".mxf"), retain_days=14.0,
                               dry_run=True, now=None, protected_paths=None, verify_durable=None):
    """Only isolated tests supply a verifier. No HTTP/config option enables deletion."""
    dry = dry_run or verify_durable is None
    report = dict(ok=False, dryRun=dry, retainDays=retain_days, deletedMasters=[],
                  deletedTakeDirs=[], skippedRecent=0, skippedUnmatched=0, skippedProtected=0,
                  freedBytes=0, errors=[], decisions=[], checkedAt=datetime.now().isoformat(timespec="seconds"))
    if not math.isfinite(retain_days) or retain_days < 0:
        raise ValueError("Invalid retention age")
    cutoff = (time.time() if now is None else now) - retain_days * 86400
    protected = {Path(p).resolve() for p in protected_paths or () if p}
    takes = source_root / "TAKES"
    for root in (source_root, delivery_root, audio_delivery_root):
        if root is not None and not (is_volume_mounted(root) and no_links(root) and root.is_dir()):
            return {**report, "error": f"Unsafe or not mounted: {root}"}
    if source_root.samefile(delivery_root):
        return {**report, "error": "Source and delivery are the same directory"}

    def consider(path, remote, group):
        decision = {"path": str(path), "action": "blocked"}
        report["decisions"].append(decision)

        def skip(reason):
            decision["action"] = reason
            report[reason] += 1

        try:
            if not no_links(path):
                return skip("skippedUnmatched")
            if any(path.resolve().is_relative_to(p) or p.is_relative_to(path.resolve()) for p in protected):
                return skip("skippedProtected")
            files = sorted(path.iterdir()) if group else [path]
            if not files or any(not f.is_file() or f.is_symlink() or f.name.startswith(".")
                                or (group and f.suffix.lower() != ".wav") for f in files):
                return skip("skippedUnmatched")
            if any(f.stat().st_mtime > cutoff for f in files):
                return skip("skippedRecent")
            pairs = [(f, remote / f.name if group else remote) for f in files]
            def snapshot():
                evidence = []
                for f, d in pairs:
                    if not all(no_links(p) and is_volume_mounted(p) and p.is_file() for p in (f, d)):
                        return None
                    if f.samefile(d) or f.stat().st_size <= (44 if group else 0) or f.stat().st_size != d.stat().st_size:
                        return None
                    evidence.append((identity(f), identity(d)))
                return evidence
            before = snapshot()
            if not before or (verify_durable and not all(verify_durable(f, d) is True for f, d in pairs)):
                return skip("skippedUnmatched")
            if snapshot() != before or (group and sorted(path.iterdir()) != files):
                return skip("skippedUnmatched")
            size = sum(f.stat().st_size for f in files)
            if not dry:
                for (f, d), ids in zip(pairs, before):
                    if not all(is_volume_mounted(p) and no_links(p) for p in (f, d)) or (identity(f), identity(d)) != ids:
                        raise OSError("Retention identity changed")
                    f.unlink()
                if group:
                    path.rmdir()
            decision["action"] = "preview" if dry else "deleted"
            report["deletedTakeDirs" if group else "deletedMasters"].append(
                {"path": str(path), "name": path.name, "bytes": size})
            report["freedBytes"] += size
        except OSError as exc:
            report["errors"].append(f"{path}: {exc}")

    for path in sorted(source_root.iterdir()):
        if not path.name.startswith(".") and path.suffix.lower() in extensions:
            consider(path, delivery_root / path.name, False)
    if audio_delivery_root and no_links(takes) and takes.is_dir():
        for path in sorted(takes.iterdir()):
            if not path.name.startswith("."):
                consider(path, audio_delivery_root / path.name, True)
    report["freedGB"] = round(report["freedBytes"] / 1e9, 3)
    report["ok"] = not report["errors"]
    return report
