"""Local-only, selected Sony downloads. No recording, deletion or delivery calls.

SDK catalogs are views of accessible content, not raw card images. Handles are
never trusted across connections: the helper re-enumerates a stable source key
before every transfer. Checksums verify the local copy on resume, not the card.
"""
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid


def normalize_mac(value):
    return "".join(c.upper() for c in str(value or "") if c.isalnum())


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class SonyBackend:
    def __init__(self, helper, environment):
        self.helper = str(Path(helper).resolve())
        self.environment = environment

    def run(self, camera, action, extra=(), progress=None, payload_suffix=""):
        command = [self.helper, "--camera", camera["id"], "--mac", camera["mac"],
                   "--action", action]
        if camera.get("ip"):
            command += ["--ip", camera["ip"]]
        command += list(extra)
        env = self.environment(command)
        if camera.get("password"):
            env["SONY_REC_PASSWORD"] = camera["password"]
        proc = subprocess.Popen(command, cwd=str(Path(self.helper).parent), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        lines = queue.Queue()

        def read():
            try:
                for line in proc.stdout:
                    lines.put(line.rstrip())
            finally:
                lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        result = None
        deadline = time.monotonic() + (180 if action == "download-selected" else 120)
        last_size = -1
        temp_path = Path(extra[extra.index("--dest") + 1]) / "payload.part" if "--dest" in extra else None
        try:
            while True:
                try:
                    line = lines.get(timeout=0.5)
                except queue.Empty:
                    line = ""
                written = temp_path
                if temp_path and not temp_path.exists() and payload_suffix:
                    written = Path(str(temp_path) + payload_suffix)
                if written and written.is_file() and not written.is_symlink():
                    size = written.stat().st_size
                    if size != last_size:
                        last_size = size
                        deadline = time.monotonic() + 180
                        if progress:
                            progress(size)
                if time.monotonic() > deadline:
                    raise RuntimeError("Sony operation stopped making progress; helper terminated")
                if line is None:
                    break
                if line.startswith("SONY_REC_RESULT "):
                    result = json.loads(line[len("SONY_REC_RESULT "):])
            proc.wait(timeout=10)
            if not result or proc.returncode != 0 or not result.get("ok"):
                raise RuntimeError((result or {}).get("error") or "Sony helper failed without a valid result")
            if result.get("camera") != camera["id"] or normalize_mac(result.get("mac")) != normalize_mac(camera["mac"]):
                raise RuntimeError("Sony helper returned the wrong camera identity")
            return result
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()

    def idle(self, camera):
        return self.run(camera, "browse-idle")

    def inventory(self, camera):
        return self.run(camera, "inventory")

    def download(self, camera, entry, directory, progress):
        result = self.run(camera, "download-selected",
                          ["--source-key", entry["sourceKey"], "--dest", str(directory)], progress,
                          payload_suffix=Path(entry["fileName"]).suffix)
        if result.get("sourceKey") != entry["sourceKey"] or result.get("sizeBytes") != entry["sizeBytes"]:
            raise RuntimeError("Downloaded source does not match the selection")
        return result


class RecordingBrowser:
    def __init__(self, backend, publish=None, disk_usage=shutil.disk_usage):
        self.backend = backend
        self.publish = publish or (lambda camera_id, value: None)
        self.disk_usage = disk_usage
        self.lock = threading.Lock()
        self.catalogs = {}
        self.states = {}

    def update(self, camera_id, **updates):
        with self.lock:
            state = self.states.setdefault(camera_id, {})
            state.update(updates)
            value = copy.deepcopy(state)
        self.publish(camera_id, value)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.states)

    @staticmethod
    def destination(camera):
        raw = camera.get("ingestFolder")
        if not raw or not Path(raw).is_absolute():
            raise ValueError("Camera must have an absolute local ingestFolder")
        path = Path(raw).expanduser()
        if len(path.parts) >= 3 and path.parts[1] == "Volumes" and not Path(*path.parts[:3]).is_mount():
            raise ValueError("Destination volume is not mounted")
        if path.is_symlink():
            raise ValueError("Camera destination must not be a symlink")
        return path

    def inventory(self, camera):
        destination = self.destination(camera)
        result = self.backend.inventory(camera)
        if result.get("camera") != camera["id"] or normalize_mac(result.get("mac")) != normalize_mac(camera["mac"]):
            raise ValueError("Inventory camera identity mismatch")
        files = result.get("files")
        if not isinstance(files, list):
            raise ValueError("Sony returned no file inventory")
        seen = set()
        for entry in files:
            if not isinstance(entry.get("sourceKey"), str) or not entry["sourceKey"]:
                raise ValueError("Inventory entry has no source identity")
            if entry["sourceKey"] in seen:
                raise ValueError("Ambiguous duplicate source identity; inventory cannot be selected safely")
            seen.add(entry["sourceKey"])
            size = entry.get("sizeBytes")
            if type(size) is not int or size < 0:
                raise ValueError("Inventory entry has an invalid size")
            name = entry.get("fileName", "")
            if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                raise ValueError("Sony returned an unsafe filename")
            entry["id"] = hashlib.sha256(entry["sourceKey"].encode()).hexdigest()
        catalog = {**result, "catalogId": uuid.uuid4().hex, "checkedAt": time.time(),
                   "destination": str(destination), "files": files, "fileCount": len(files),
                   "totalBytes": sum(x["sizeBytes"] for x in files)}
        with self.lock:
            self.catalogs[camera["id"]] = copy.deepcopy(catalog)
        self.update(camera["id"], status="ready", catalog=catalog, error=None)
        return catalog

    def selection(self, camera, catalog_id, ids):
        with self.lock:
            catalog = copy.deepcopy(self.catalogs.get(camera["id"]))
        if not catalog or catalog["catalogId"] != catalog_id:
            raise ValueError("Refresh this camera's recording list before downloading")
        if time.time() - catalog["checkedAt"] > 30 * 60:
            raise ValueError("Recording list expired; browse again before downloading")
        if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
            raise ValueError("Select one or more distinct recording files")
        by_id = {x["id"]: x for x in catalog["files"]}
        if any(x not in by_id for x in ids):
            raise ValueError("Selected recording is not in this camera's inventory")
        if str(self.destination(camera)) != catalog["destination"]:
            raise ValueError("Destination changed; browse again")
        selected = [by_id[x] for x in ids]
        total = sum(x["sizeBytes"] for x in selected)
        root = self.destination(camera) / "Selected recordings"
        manifest = self.load_manifest(camera, root)
        # Receipts identify resume candidates cheaply for HTTP preflight. The
        # worker must rehash each candidate before trusting or skipping it.
        remaining = sum(x["sizeBytes"] for x in selected
                        if not self.resume_candidate(root, manifest, x))
        existing = self.destination(camera)
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        margin = max(1024 ** 3, math.ceil(remaining * 0.05))
        free = self.disk_usage(existing).free
        if free < remaining + margin:
            raise ValueError("Insufficient free space for selection plus 5% margin (minimum 1 GiB)")
        return catalog, selected, {"selectedBytes": total, "remainingBytes": remaining,
                                   "marginBytes": margin, "freeBytes": free}

    @staticmethod
    def load_manifest(camera, root):
        path = root / "manifest.json"
        manifest = {"version": 1, "camera": camera["id"], "mac": camera["mac"], "files": {}}
        if path.exists():
            if path.is_symlink():
                raise ValueError("Manifest must not be a symlink")
            manifest = json.loads(path.read_text())
            if (manifest.get("camera") != camera["id"]
                    or normalize_mac(manifest.get("mac")) != normalize_mac(camera["mac"])
                    or not isinstance(manifest.get("files"), dict)):
                raise ValueError("Manifest belongs to another camera or has invalid file records")
        return manifest

    @staticmethod
    def resume_candidate(root, manifest, entry):
        final = root / entry["id"] / entry["fileName"]
        record = manifest["files"].get(entry["id"], {})
        return (not final.is_symlink() and final.is_file()
                and record.get("status") == "verified" and record.get("source") == entry
                and record.get("destination") == str(final)
                and final.stat().st_size == entry["sizeBytes"] and bool(record.get("sha256")))

    def download(self, camera, catalog_id, ids):
        catalog, selected, space = self.selection(camera, catalog_id, ids)
        # Same stable source always has the same isolated path; duplicate names
        # from different slots/folders never collide. New card content changes ID.
        root = self.destination(camera) / "Selected recordings"
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink():
            raise ValueError("Selected-recording destination must not be a symlink")
        manifest_path = root / "manifest.json"
        manifest = self.load_manifest(camera, root)
        manifest["lastSelection"] = {"catalogId": catalog_id, "selectedIds": ids,
                                     "approvedAt": time.time()}
        for entry in selected:
            if not self.resume_candidate(root, manifest, entry):
                manifest["files"][entry["id"]] = {
                    "source": entry, "expectedSize": entry["sizeBytes"],
                    "destination": str(root / entry["id"] / entry["fileName"]),
                    "status": "pending", "error": None}
        write_json(manifest_path, manifest)
        done = 0
        completed_bytes = 0
        errors = []
        warnings = []
        self.update(camera["id"], status="copying", selectedCount=len(selected), completedCount=0,
                    selectedBytes=space["selectedBytes"], completedBytes=0, currentBytes=0,
                    currentFile=None, errors=[], manifest=str(manifest_path), space=space)
        for entry in selected:
            identity = entry["id"]
            folder = root / identity
            folder.mkdir(exist_ok=True)
            if folder.is_symlink():
                raise ValueError("Recording folder must not be a symlink")
            final = folder / entry["fileName"]
            record = manifest["files"].get(identity, {})
            self.update(camera["id"], status="copying", currentFile=entry["fileName"], currentBytes=0)
            try:
                if final.exists() or final.is_symlink():
                    self.update(camera["id"], status="verifying-local-checksum")
                    if (self.resume_candidate(root, manifest, entry)
                            and record.get("sha256") == sha256(final)):
                        done += 1
                        completed_bytes += entry["sizeBytes"]
                        continue
                    raise ValueError("Conflicting destination exists; it will not be overwritten")
                record = {"source": entry, "expectedSize": entry["sizeBytes"],
                          "destination": str(final), "status": "transferring", "error": None}
                manifest["files"][identity] = record
                write_json(manifest_path, manifest)
                # Fresh attempt directory preserves an interrupted partial file
                # and prevents SDK overwrite or accidental reuse as verified data.
                temporary = Path(tempfile.mkdtemp(prefix=".partial-", dir=str(folder)))
                record["temporaryDirectory"] = str(temporary)
                write_json(manifest_path, manifest)
                self.backend.download(camera, entry, temporary,
                                      lambda size: self.update(camera["id"], currentBytes=size))
                payload = temporary / "payload.part"
                if payload.is_symlink() or not payload.is_file() or payload.stat().st_size != entry["sizeBytes"]:
                    raise ValueError("Transfer completion size verification failed")
                self.update(camera["id"], status="verifying-local-checksum")
                digest = sha256(payload)
                # link is atomic and fails if a conflicting destination appeared.
                with payload.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.link(payload, final)
                record.update(status="verified", sha256=digest, verifiedAt=time.time(),
                              verification="SDK completion + expected size; SHA-256 is local only")
                write_json(manifest_path, manifest)
                done += 1
                completed_bytes += entry["sizeBytes"]
                try:
                    payload.unlink()
                    temporary.rmdir()
                except OSError as exc:
                    record["cleanupWarning"] = str(exc)
                    warnings.append({"fileName": entry["fileName"], "warning": str(exc)})
                    write_json(manifest_path, manifest)
            except Exception as exc:
                record.update(status="failed", error=str(exc))
                manifest["files"][identity] = record
                errors.append({"fileName": entry["fileName"], "error": str(exc)})
                write_json(manifest_path, manifest)
                # Do not continue reconnecting after a transfer/session failure.
                break
            finally:
                self.update(camera["id"], completedCount=done, completedBytes=completed_bytes,
                            currentBytes=0, errors=errors)
        self.update(camera["id"], status="complete" if done == len(selected) else "partial-failure",
                    currentFile=None, completedCount=done, completedBytes=completed_bytes,
                    currentBytes=0, errors=errors, warnings=warnings)
        return {"ok": done == len(selected), "completedCount": done, "errors": errors,
                "manifest": str(manifest_path)}
