"""Staging only. No service management or live deployment entry point."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile

PIN = "923FC31745FF1747BF39F889EA014B5B0E5EACD9"
V4 = "StudioOS V4 Service.app"
APPS = {V4: "com.buildstudio.studioos.v4service", "StudioOS.app": "jimbrouwer.studioOS-Notifactionv1"}
SHIMS = ("companion_arm_with_fx30", "strict_studio_arm_v4_local", "strict_studio_record_v4_local",
         "strict_studio_record_v4_local_launch", "strict_studio_stop_v4_local",
         "record_no_camera_v4_local", "safe_cameras_off_v4_local")
REQUIRED = [*APPS, "fx30_bridge/bridge.py", "fx30_bridge/sony-rec", "arm_fx30_studio.sh",
            "start_fx30_studio.command", "Companion/export.json", "scripts/studio_command.py",
            *(name + ".command" for name in SHIMS)]
MACHO = {bytes.fromhex(m) for m in ("cffaedfe", "feedfacf", "cafebabe", "cafebabf", "cefaedfe")}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def require_identity(fingerprint, identifier, app):
    require(fingerprint == PIN and identifier == APPS[app], "Unexpected signer or bundle identity")


def verify_code(path, app=None):
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(path)], check=True)
    with tempfile.TemporaryDirectory() as directory:
        prefix = Path(directory) / "cert"
        subprocess.run(["/usr/bin/codesign", "-d", "--extract-certificates", str(prefix), str(path)], check=True)
        fingerprint = hashlib.sha1((Path(directory) / "cert0").read_bytes()).hexdigest().upper()
        require(fingerprint == PIN, "Untrusted leaf")
        if app:
            bundle = plistlib.loads((path / "Contents/Info.plist").read_bytes())
            require_identity(fingerprint, bundle["CFBundleIdentifier"], app)


def inventory(root):
    result = {}
    for item in sorted(root.rglob("*")):
        relative = str(item.relative_to(root))
        if item.is_symlink():
            require(item.resolve(strict=True).is_relative_to(root) and not os.path.isabs(os.readlink(item)),
                    "External staged link")
            result[relative] = "link " + os.readlink(item)
        elif not item.is_dir() and relative != "release.json":
            require(item.is_file() and item.stat().st_nlink == 1, "Unsupported staged object")
            with item.open("rb") as f:
                digest = hashlib.sha256()
                for block in iter(lambda: f.read(1048576), b""):
                    digest.update(block)
            result[relative] = digest.hexdigest()
    return result


def validate_release(root, sha):
    root = root.resolve(strict=True)
    require(re.fullmatch("[0-9a-f]{40}", sha), "Full release SHA required")
    require(all((root / x).exists() and not (root / x).is_symlink() for x in REQUIRED), "Incomplete release")
    require(not (root / "release.json").is_symlink(), "Invalid manifest")
    actual = inventory(root)
    manifest = json.loads((root / "release.json").read_text())
    require(manifest.get("revision") == sha and manifest.get("files") == actual, "Mixed or modified release")
    require(all(manifest.get("components", {}).get(k) == sha for k in REQUIRED), "Component version mismatch")
    require(json.loads((root / "Companion/export.json").read_text()), "Empty mapping")
    for name in APPS:
        bundle = root / name
        verify_code(bundle, name)
        for child in bundle.rglob("*"):
            if child.is_symlink() or not child.is_file():
                continue
            with child.open("rb") as f:
                if f.read(4) in MACHO:
                    verify_code(child)
    for helper in ("coreaudio_capture", "coremidi_send"):
        require(any(f.is_file() and os.access(f, os.X_OK) for f in (root / V4).rglob(helper)), "Missing helper")
    verify_code(root / "fx30_bridge/sony-rec")
    return True


def idle(data):
    require(isinstance(data, dict), "No service evidence")
    control = data.get("studioOrchestrator")
    require(isinstance(control, dict) and isinstance(data.get("postRecord"), dict), "Malformed snapshot")
    require(data.get("ok") is True and data.get("recording") is False and data.get("stale") is False
            and data.get("writerProtected") is False and data["postRecord"].get("state") in ("idle", "complete")
            and control.get("state") == "standby" and control.get("maintenance") is True
            and "criticalError" in control and control["criticalError"] is None
            and isinstance(control.get("midi"), dict) and control["midi"].get("state") == "idle"
            and all(control.get(k) is False for k in ("partialRecording", "camerasStarted",
                                                       "reconciliationRequired", "rodecasterMidiActive")),
            "No fresh, reserved idle state")


def healthy(data, version):
    if not isinstance(data, dict) or data.get("revision") != version:
        return False
    checks = ("v4", "studio", "fx30", "companion", "meters", "networkVolume",
              "hardwareReady", "signature", "configPreserved", "jobsPreserved")
    return all(data.get(item) is True for item in checks)


def rehearse(root, verify, snapshot, reservation, startup, *, first_install=False):
    """Test on a disposable tree only. Callbacks return explicit positive evidence."""
    root = root.resolve(strict=True)
    require(root.is_relative_to(Path(tempfile.gettempdir()).resolve()) and root != Path(tempfile.gettempdir()).resolve(),
            "Rehearsal requires disposable copies")
    current, staged = root / "current", root / "staged"
    def started(path):
        return healthy(startup(path), json.loads((path / "release.json").read_text())["revision"])
    data = ["State", "Config", "LaunchAgents", "Companion"]
    require(not any(p.is_symlink() for p in root.iterdir()), "Unexpected link")
    require(verify(staged) is True, "Signature or version failure")
    if first_install:
        require(not any((root / p).exists() for p in [*data, "current"]), "Existing installation")
    else:
        require(current.is_dir() and verify(current) is True, "Missing trusted rollback set")
    require(reservation() is True, "No maintenance window")
    backup = root / "StudioOS-backups/previous"
    if not first_install:
        idle(snapshot())
        backup.mkdir(parents=True)
        for item in [*data, "current"]:
            shutil.copytree(root / item, backup / item, symlinks=True)
            require(inventory((root / item).resolve()) == inventory((backup / item).resolve()), "Backup mismatch")
            manifest = root / item / "release.json"
            if manifest.exists():
                require(manifest.read_bytes() == (backup / item / "release.json").read_bytes(), "Changed revision")
        require(verify(backup / "current") is True, "Invalid rollback copy")
        idle(snapshot())
    require(verify(staged) is True and reservation() is True, "Stage or reservation changed")
    prior = root / "rollback"
    require(not prior.exists() and not (root / "failed").exists(), "Unresolved previous transaction")
    if not first_install:
        current.rename(prior)
    try:
        staged.rename(current)
        require(verify(current) is True and started(current), "Startup health failed")
    except Exception as exc:
        if current.exists():
            current.rename(root / "failed")
        if not first_install:
            prior.rename(current)
            require(verify(current) is True and started(current), "Rollback needs operator attention")
        raise RuntimeError("Candidate withdrawn. Preserve current state and logs.") from exc


def stage(source, sha):
    # Work only on a new private copy. Never sign an input or installed app in place.
    output = Path(tempfile.mkdtemp(prefix="studioos-stage-")) / "release"
    shutil.copytree(source, output, symlinks=True)
    inventory(output)
    require(all((output / k).exists() and not (output / k).is_symlink() for k in REQUIRED), "Incomplete stage")
    require(not (output / "release.json").is_symlink(), "Invalid manifest")
    manifest = json.loads((output / "release.json").read_text())
    require(manifest["revision"] == sha and manifest["files"] == inventory(output), "Source mismatch")
    for name in [*APPS, "fx30_bridge/sony-rec"]:
        subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", PIN, str(output / name)], check=True)
    manifest["files"] = inventory(output)
    (output / "release.json").write_text(json.dumps(manifest, sort_keys=True))
    validate_release(output, sha)
    print("Verified stage only", output)


if __name__ == "__main__":
    stage(Path(sys.argv[1]), sys.argv[2])
