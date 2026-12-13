"""Regression gates from the ad21fe6 offline replay. Only generated media."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import queue
from concurrent.futures import ThreadPoolExecutor
from storage_manager import StorageManager
from studio_orchestrator import StudioOrchestrator
from control_fakes import Cameras
import unittest
from unittest.mock import MagicMock, patch

from ingest import copy_verified
from retention import prune_verified_local_media
from v4_bridge import Bridge


class DeliverySafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name)
        self.src, self.dst = self.p / "masters", self.p / "remote"
        self.src.mkdir()
        self.dst.mkdir()
        self.clip = self.src / "Channel1.mov"
        self.clip.write_bytes(b"12345")
        os.utime(self.clip, (1, 1))

    def test_wrong_directory(self):
        other = self.dst / "other"
        other.mkdir()
        (other / self.clip.name).write_bytes(b"XXXXX")
        report = prune_verified_local_media(self.src, self.dst)
        self.assertTrue(self.clip.exists())
        self.assertFalse(report["deletedMasters"])

    def test_default_and_pending(self):
        shutil.copy(self.clip, self.dst)
        self.assertTrue(prune_verified_local_media(self.src, self.dst)["dryRun"])
        prune_verified_local_media(self.src, self.dst, dry_run=False, protected_paths=[self.clip])
        self.assertTrue(self.clip.exists())

    def test_collision(self):
        dest = self.dst / self.clip.name
        dest.write_bytes(b"XXXXX")
        with patch("ingest._is_external_or_cloud_volume", return_value=True):
            with self.assertRaises(OSError):
                copy_verified([self.clip], self.src, self.dst, cloud_readback_limit_bytes=4)
        self.assertEqual(dest.read_bytes(), b"XXXXX")

    def test_short_write(self):
        with patch("ingest.os.fsync", side_effect=lambda fd: os.ftruncate(fd, 2)):
            with self.assertRaises(OSError):
                copy_verified([self.clip], self.src, self.dst, verify_readback=False)
        self.assertEqual(list(self.dst.iterdir()), [])

    def take(self, picture, duration, count=4, persisted=False):
        take = self.src / "TAKES" / "test"
        take.mkdir(parents=True)
        def ff(*args):
            subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)
        stems = {}
        ref = take / "main_mix.wav"
        ff("-f", "lavfi", "-i", f"anoisesrc=color=pink:sample_rate=48000:duration={duration}:seed=12345",
           "-ac", "2", "-c:a", "pcm_s24le", ref)
        for name in ("main_mix", "mic1", "mic2", "mic3")[:count]:
            wav = take / (name + ".wav")
            if wav != ref:
                ff("-i", ref, "-ac", "1", "-c:a", "pcm_s24le", wav)
            stems[name] = {"ok": True, "file_path": str(wav)}
        files = [self.src / f"Channel{i}.mov" for i in range(1, 4)]
        ff("-f", "lavfi", "-i", f"color=s=256x144:r=25:d={picture}", "-i", ref,
           "-c:v", "libx264", "-c:a", "copy", files[0])
        for path in files[1:]:
            shutil.copy(files[0], path)
        if not count:
            ref.unlink()
        b = Bridge.__new__(Bridge)
        b.source_root, b.delivery_root = self.src, self.dst
        b.audio_delivery_root, b.proxy_delivery_root, b.proxy_working_root = [self.p / k for k in ("audio","proxy","work")]
        b.local_only, b.backup_root, b.post_status = False, None, {}
        b.post_cancel_event = threading.Event()
        b.stable_seconds, b.settle_timeout_seconds, b.proxy_extensions = .01, 2, {".mov"}
        b.ffmpeg_path, b.ffprobe_path = shutil.which("ffmpeg"), shutil.which("ffprobe")
        b.proxy_height, b.proxy_video_bitrate, b.proxy_audio_bitrate = 144, "1M", "192k"
        b.mac_notifications = False
        b.email_notifier, b._persist_runtime_state = MagicMock(), MagicMock()
        b._run_recovery_after_post = lambda job: None
        job = {"files": files, "id": "test", "local_take_dir": str(take),
               "manifest": ["Channel1", "Channel2", "Channel3"],
               "audio_backup": {"ok": bool(count), "file_path": str(ref), "stem_files": stems}}
        with contextlib.redirect_stdout(io.StringIO()):
            if persisted:
                result = self.transfer_during_shutdown(b, job)
            else:
                result = b._process_post_job(job)
        expected = count == 4 and picture == duration
        self.assertEqual(b.post_status["state"], "complete" if expected else "attention")
        self.assertIs(result["ok"], expected)
        self.assertIs(b.last_result["ok"], expected)
        self.assertEqual(b.email_notifier.notify_post_record_complete.call_count, int(expected))
        if picture < duration:
            self.assertEqual(len(result["sync_check"]["truncated_cameras"]), 3)

    def transfer_during_shutdown(self, b, job):
        config = {"storagePolicy": {"stateFile": str(self.p / "jobs.json")}}
        b.storage_manager = StorageManager(config)
        writes = []
        write = b.storage_manager._write_state
        def track(snapshot):
            write(snapshot)
            writes.append(((snapshot.get("postRecordVerification") or {}).get("state"),
                           snapshot["deliveryJobs"]["test"]["state"]))
        b.storage_manager._write_state = track
        del b._persist_runtime_state
        b.recording = False
        b.audio_backup = MagicMock()
        b.audio_backup.status.return_value = {"recording": False}
        b.extensions = {".mov"}
        b.post_queue = queue.Queue()
        b.orchestrator = o = StudioOrchestrator(b, config)
        b._restore_jobs()
        now = time.time()
        job.update(notBefore=now-60, sessionStartedAt=now-7, sessionStoppedAt=now,
                   stopConfirmed=True, existing=[], closed=False)
        b._save_job(job, "queued")
        self.assertTrue(o._is_just_in_protected())
        b._restore_jobs()
        restored = b.post_queue.get_nowait()
        blocked, release = threading.Event(), threading.Event()
        def copy(*args, **kwargs):
            progress = kwargs["progress"]
            def pause(update):
                progress(update)
                if update.get("bytesCopied", 0) and not blocked.is_set():
                    blocked.set()
                    self.assertTrue(release.wait(5))
            kwargs["progress"] = pause
            return copy_verified(*args, **kwargs)
        o._inspect_just_in_process = lambda: {"running": False}
        o._power_kasa = MagicMock(return_value={"ok": True, "desiredOn": False})
        with patch("v4_bridge.copy_verified", side_effect=copy), patch(
                "studio_orchestrator._http_json", side_effect=Cameras()), ThreadPoolExecutor(1) as worker:
            future = worker.submit(b._process_post_job, restored)
            try:
                self.assertTrue(blocked.wait(10))
                self.assertFalse(o._is_just_in_protected())
                self.assertTrue(o.cams_off()["lucidLinkContinuing"])
                self.assertFalse(b.post_cancel_event.is_set())
            finally:
                release.set()
            result = future.result(timeout=30)
        persisted = StorageManager(config)._state()
        self.assertEqual(persisted["deliveryJobs"]["test"]["state"], "complete")
        self.assertEqual(len(persisted["postRecordVerification"]["receipts"]), 10)
        self.assertFalse([row for row in writes if "complete" in row and row != ("complete", "complete")])
        return result

    def test_real_transfer_after_restart_during_shutdown(self):
        self.take(7, 7, persisted=True)

    def test_long_audio_short_picture(self):
        self.take(1, 15)

    def test_short_reference(self):
        self.take(1, 7)

    def test_missing_stem(self):
        self.take(7, 7, 3)

    def test_zero_stems(self):
        self.take(7, 7, 0)

    def test_complete(self):
        self.take(7, 7)

    def test_unowned_proxy_collision(self):
        from ingest import create_proxies
        target = self.dst / "Channel1_PROXY.mp4"
        target.write_bytes(b"unrelated")
        with patch("ingest._valid_media", return_value=True), self.assertRaises(FileExistsError):
            create_proxies([self.clip], self.src, self.dst)
        self.assertEqual(target.read_bytes(), b"unrelated")

    def test_interrupted_publication(self):
        with patch("ingest.publish", side_effect=OSError("rename failed")), self.assertRaises(OSError):
            copy_verified([self.clip], self.src, self.dst)
        self.assertEqual(list(self.dst.iterdir()), [])
        self.assertTrue(self.clip.exists())

    def test_lost_mount_and_hidden_media(self):
        dest = self.dst / self.clip.name
        shutil.copyfile(self.clip, dest)
        with patch("retention.is_volume_mounted", return_value=True) as mounted:
            def unmount(*args):
                mounted.return_value = False
                return True
            prune_verified_local_media(self.src, self.dst, dry_run=False, verify_durable=unmount)
        self.assertTrue(self.clip.exists())
        take = self.src / "TAKES/a"
        take.mkdir(parents=True)
        (take / ".master.mov").write_bytes(b"master")
        (take / "main_mix.wav").write_bytes(b"a"*500)
        shutil.copytree(take, self.dst / "a")
        prune_verified_local_media(self.src, self.dst, audio_delivery_root=self.dst, retain_days=0,
                                   dry_run=False, verify_durable=lambda *_: True)
        self.assertTrue((take / ".master.mov").exists())
        self.assertTrue((take / "main_mix.wav").exists())

    def test_pending_manual_entry(self):
        b = Bridge.__new__(Bridge)
        b.lock, b.recording, b.local_only = threading.Lock(), False, False
        b.source_root, b.delivery_root, b.proxy_extensions = self.src, self.dst, {".mov"}
        b.post_status = {"state": "idle"}
        shutil.copyfile(self.clip, self.dst / self.clip.name)
        b.storage_manager = MagicMock()
        for phase in ("deferred", "failed", "cancelled", "stop_unknown", "queued"):
            b.storage_manager._state.return_value = {"deliveryJobs": {"a": {"state": phase, "files": []}}}
            report = b.prune_local_media(dry_run=False)
            self.assertTrue(report["dryRun"])
            self.assertEqual(report["skippedProtected"], 1, phase)
            self.assertTrue(self.clip.exists())
