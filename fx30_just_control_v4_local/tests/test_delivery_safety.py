"""Regression gates from the ad21fe6 offline replay. Only generated media."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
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

    def take(self, picture, duration, count=4):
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
            result = b._process_post_job(job)
        expected = count == 4 and picture == duration
        self.assertEqual(b.post_status["state"], "complete" if expected else "attention")
        self.assertIs(result["ok"], expected)
        self.assertIs(b.last_result["ok"], expected)
        self.assertEqual(b.email_notifier.notify_post_record_complete.call_count, int(expected))
        if picture < duration:
            self.assertEqual(len(result["sync_check"]["truncated_cameras"]), 3)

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
