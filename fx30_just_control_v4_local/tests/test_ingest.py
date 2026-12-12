import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ingest import OperationCancelled, copy_verified, create_proxies, movie_files, stable_files, stable_paths


class IngestTests(unittest.TestCase):
    def test_stable_paths_waits_for_an_exact_path_to_appear(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "late.mov"

            def publish():
                time.sleep(0.05)
                target.write_bytes(b"complete")

            thread = threading.Thread(target=publish)
            thread.start()
            result = stable_paths(
                [target], stable_seconds=0.05, settle_timeout_seconds=1
            )
            thread.join()
            self.assertEqual(result, [target])

    def test_copy_is_verified_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            clip = source / "Channel1" / "clip.mov"
            clip.parent.mkdir()
            clip.write_bytes(b"test recording")

            files = stable_files(source, {".mov"}, not_before=clip.stat().st_mtime - 1, stable_seconds=0, settle_timeout_seconds=0)
            self.assertEqual(files, [clip])
            first = copy_verified(files, source, destination)
            second = copy_verified(files, source, destination)
            self.assertTrue(first[0]["verified"])
            self.assertFalse(first[0]["skipped"])
            self.assertTrue(second[0]["skipped"])
            self.assertEqual((destination / "Channel1" / "clip.mov").read_bytes(), b"test recording")

    def test_movie_files_ignores_hidden_macos_sidecars(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            root.joinpath("clip.mp4").write_bytes(b"x")
            root.joinpath("._clip.mp4").write_bytes(b"x")
            self.assertEqual([p.name for p in movie_files(root, {".mp4"})], ["clip.mp4"])

    def test_cancelled_copy_removes_partial_and_preserves_existing_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            destination.mkdir()
            clip = source / "clip.mov"
            delivered = destination / "clip.mov"
            clip.write_bytes(b"new recording" * 1024)
            delivered.write_bytes(b"previous verified delivery")
            cancelled = threading.Event()

            def request_cancel(_progress):
                cancelled.set()

            with self.assertRaises(OperationCancelled):
                copy_verified(
                    [clip],
                    source,
                    destination,
                    cancel_event=cancelled,
                    progress=request_cancel,
                )

            self.assertEqual(delivered.read_bytes(), b"previous verified delivery")
            self.assertFalse((destination / ".clip.mov.partial").exists())

    def test_stable_paths_only_checks_the_session_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "first.mov"
            later = root / "later.mov"
            first.write_bytes(b"closed take")
            snapshot = [first]
            later.write_bytes(b"next take")
            self.assertEqual(stable_paths(snapshot, stable_seconds=0, settle_timeout_seconds=0), [first])

    def test_create_proxy_and_verify_media(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            proxies = root / "proxies"
            source.mkdir()
            clip = source / "camera.mov"
            import subprocess

            subprocess.run(
                [
                    "/opt/homebrew/bin/ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=320x180:rate=25",
                    "-t",
                    "0.2",
                    "-c:v",
                    "prores_ks",
                    str(clip),
                ],
                check=True,
            )
            receipts = create_proxies([clip], source, proxies, height=180)
            self.assertTrue(receipts[0]["verified"])
            self.assertTrue(Path(receipts[0]["proxy"]).is_file())

    def test_cancelled_proxy_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            proxies = root / "proxies"
            source.mkdir()
            clip = source / "camera.mov"
            clip.write_bytes(b"recording")

            def cancelled_ffmpeg(command, **_kwargs):
                Path(command[-1]).write_bytes(b"unfinished proxy")
                raise OperationCancelled("cancelled")

            with patch("ingest._run_cancellable", side_effect=cancelled_ffmpeg):
                with self.assertRaises(OperationCancelled):
                    create_proxies([clip], source, proxies)

            self.assertFalse((proxies / ".camera_PROXY.partial.mp4").exists())

    def test_copy_verified_skips_same_file_without_hashing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            clip = root / "master.mov"
            clip.write_bytes(b"4k prores master")
            with patch("ingest.sha256", side_effect=AssertionError("should not hash same file")):
                receipts = copy_verified([clip], root, root)
            self.assertEqual(len(receipts), 1)
            self.assertTrue(receipts[0]["skipped"])
            self.assertTrue(receipts[0]["verified"])

    def test_copy_verified_skips_cloud_readback_hash_for_large_volume_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            dst = root / "cloud"
            src.mkdir()
            clip = src / "big_master.mov"
            clip.write_bytes(b"M" * 4096)
            with patch("ingest._is_external_or_cloud_volume", return_value=True), \
                 patch("ingest.sha256", side_effect=AssertionError("must not re-read cloud destination for SHA-256")):
                receipts = copy_verified([clip], src, dst, cloud_readback_limit_bytes=1024)
            self.assertEqual(len(receipts), 1)
            self.assertTrue(receipts[0]["verified"])
            self.assertEqual(receipts[0]["verification"], "size-fsync-cloud")
            self.assertEqual(receipts[0]["bytes"], 4096)
            self.assertEqual((dst / "big_master.mov").read_bytes(), b"M" * 4096)

    def test_create_proxies_runs_in_parallel_and_preserves_order(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            proxies = root / "proxies"
            source.mkdir()
            clips = []
            for name in ("Channel1.mov", "Channel2.mov", "Channel3.mov"):
                clip = source / name
                clip.write_bytes(b"master")
                clips.append(clip)

            lock = threading.Lock()
            active = 0
            max_active = 0
            progress_updates = []

            def fake_ffmpeg(command, **_kwargs):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.08)
                Path(command[-1]).write_bytes(b"encoded proxy")
                with lock:
                    active -= 1
                return type("Result", (), {"returncode": 0, "stderr": ""})()

            with patch("ingest._run_cancellable", side_effect=fake_ffmpeg), \
                 patch("ingest._valid_media", return_value=True):
                receipts = create_proxies(
                    clips,
                    source,
                    proxies,
                    max_workers=3,
                    progress=progress_updates.append,
                )

            self.assertGreaterEqual(max_active, 2)
            self.assertEqual(
                [Path(r["proxy"]).name for r in receipts],
                ["Channel1_PROXY.mp4", "Channel2_PROXY.mp4", "Channel3_PROXY.mp4"],
            )
            self.assertEqual(progress_updates[-1]["completedFiles"], 3)
            self.assertTrue(all(r["verified"] for r in receipts))

    def test_local_masters_with_remote_proxy_delivery_skips_master_copy(self):
        from v4_bridge import Bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            masters = root / "masters"
            proxy_work = root / "proxies_local"
            proxy_lucid = root / "lucidlink_proxies"
            masters.mkdir()
            clip = masters / "take_Channel1.mov"
            clip.write_bytes(b"4k master")

            bridge = Bridge.__new__(Bridge)
            bridge.source_root = masters
            bridge.delivery_root = masters
            bridge.backup_root = None
            bridge.proxy_working_root = proxy_work
            bridge.proxy_delivery_root = proxy_lucid
            bridge.local_only = False
            bridge.stable_seconds = 0
            bridge.settle_timeout_seconds = 1
            bridge.extensions = {".mov"}
            bridge.proxy_extensions = {".mov"}
            bridge.ffmpeg_path = "ffmpeg"
            bridge.ffprobe_path = "ffprobe"
            bridge.proxy_height = 1080
            bridge.proxy_video_bitrate = "10M"
            bridge.proxy_audio_bitrate = "192k"
            bridge.proxy_parallel_workers = 3
            bridge.post_cancel_event = threading.Event()
            bridge.post_status = {"state": "queued"}
            bridge.sync_check_enabled = False
            bridge.mac_notifications = False
            bridge._persist_runtime_state = lambda *_args, **_kwargs: None
            bridge._run_recovery_after_post = lambda *_args, **_kwargs: None

            def fake_create_proxies(files, source_root, proxy_root, **kwargs):
                self.assertEqual(kwargs.get("max_workers"), 3)
                proxy_root.mkdir(parents=True, exist_ok=True)
                out = proxy_root / f"{files[0].stem}_PROXY.mp4"
                out.write_bytes(b"proxy bytes")
                return [{"source": str(files[0]), "proxy": str(out), "bytes": 11, "skipped": False, "verified": True}]

            with patch("v4_bridge.create_proxies", side_effect=fake_create_proxies), \
                 patch("ingest.sha256", wraps=__import__("ingest").sha256) as spy_sha:
                result = bridge._process_post_job({"id": "job-1", "files": [clip]})

            self.assertEqual(result["masters"][0]["verification"], "stable-local-source")
            self.assertTrue(result["masters"][0]["verified"])
            delivered = Path(result["proxiesDelivered"][0]["destination"])
            self.assertEqual(delivered, proxy_lucid / "take_Channel1_PROXY.mp4")
            self.assertEqual(delivered.read_bytes(), b"proxy bytes")
            # Confirm sha256 was only called on the proxy files, never on the 4K master.
            hashed_paths = [call.args[0] for call in spy_sha.call_args_list]
            self.assertNotIn(clip, hashed_paths)

    def test_full_lucidlink_delivery_copies_proxies_audio_stems_and_4k_masters_in_order(self):
        from v4_bridge import Bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            masters = root / "masters"
            proxy_work = root / "proxies_local"
            lucid_masters = root / "lucid" / "Just-In Masters"
            lucid_proxies = root / "lucid" / "Just-In Proxies"
            lucid_audio = root / "lucid" / "RODECaster Audio"
            take_dir = masters / "TAKES" / "take-123"
            take_dir.mkdir(parents=True)
            clip = masters / "take_Channel1.mov"
            clip.write_bytes(b"4k master payload")

            stems = {}
            for name in ("main_mix", "mic1", "mic2", "mic3"):
                wav = take_dir / f"rodecaster_{name}_test.wav"
                wav.write_bytes(b"RIFF" + b"\x00" * 100)
                stems[name] = {"file_path": str(wav), "bytes": 104, "ok": True}

            stages = []
            bridge = Bridge.__new__(Bridge)
            bridge.source_root = masters
            bridge.delivery_root = lucid_masters
            bridge.backup_root = None
            bridge.proxy_working_root = proxy_work
            bridge.proxy_delivery_root = lucid_proxies
            bridge.audio_delivery_root = lucid_audio
            bridge.local_only = False
            bridge.stable_seconds = 0
            bridge.settle_timeout_seconds = 1
            bridge.extensions = {".mov"}
            bridge.proxy_extensions = {".mov"}
            bridge.ffmpeg_path = "ffmpeg"
            bridge.ffprobe_path = "ffprobe"
            bridge.proxy_height = 1080
            bridge.proxy_video_bitrate = "10M"
            bridge.proxy_audio_bitrate = "192k"
            bridge.proxy_parallel_workers = 3
            bridge.post_cancel_event = threading.Event()
            bridge.post_status = {"state": "queued"}
            bridge.sync_check_enabled = False
            bridge.mac_notifications = False
            bridge._persist_runtime_state = lambda *_args, **_kwargs: None
            bridge._run_recovery_after_post = lambda *_args, **_kwargs: None

            original_progress = bridge._post_progress

            def record_progress(state, *args, **kwargs):
                stages.append(state)
                return original_progress(state, *args, **kwargs)

            bridge._post_progress = record_progress

            def fake_create_proxies(files, source_root, proxy_root, **kwargs):
                proxy_root.mkdir(parents=True, exist_ok=True)
                out = proxy_root / f"{files[0].stem}_PROXY.mp4"
                out.write_bytes(b"proxy payload")
                return [{"source": str(files[0]), "proxy": str(out), "bytes": 13, "skipped": False, "verified": True}]

            job = {
                "id": "job-lucid",
                "files": [clip],
                "local_take_dir": str(take_dir),
                "audio_backup": {"ok": True, "file_path": stems["main_mix"]["file_path"], "stem_files": stems},
            }
            with patch("v4_bridge.create_proxies", side_effect=fake_create_proxies):
                result = bridge._process_post_job(job)

            self.assertEqual(
                stages,
                ["waiting_for_files", "creating_proxies", "copying_proxies", "copying_audio", "copying_masters"],
            )
            self.assertEqual((lucid_proxies / "take_Channel1_PROXY.mp4").read_bytes(), b"proxy payload")
            self.assertEqual((lucid_masters / "take_Channel1.mov").read_bytes(), b"4k master payload")
            self.assertEqual(len(result["audioDelivered"]), 4)
            for name in ("main_mix", "mic1", "mic2", "mic3"):
                delivered_wav = lucid_audio / "take-123" / f"rodecaster_{name}_test.wav"
                self.assertTrue(delivered_wav.is_file())
            self.assertTrue(all(item["verified"] for item in result["audioDelivered"]))

    def test_proxy_audio_offset_ms_shifts_audio_without_changing_video(self):
        from ingest import _proxy_audio_filter_args

        self.assertEqual(_proxy_audio_filter_args(0), [])
        self.assertEqual(
            _proxy_audio_filter_args(-230),
            ["-af", "atrim=start=0.230000,asetpts=PTS-STARTPTS,apad", "-shortest"],
        )
        self.assertEqual(
            _proxy_audio_filter_args(-230, 40.7407),
            ["-af", "atrim=start=0.230000,asetpts=PTS-STARTPTS,apad=whole_dur=40.740700,atrim=end=40.740700"],
        )
        self.assertEqual(
            _proxy_audio_filter_args(120, 40.7407),
            ["-af", "adelay=120:all=1,atrim=end=40.740700"],
        )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            proxies = root / "proxies"
            source.mkdir()
            clip = source / "Channel1.mov"
            clip.write_bytes(b"master")
            commands = []

            def fake_ffmpeg(command, **_kwargs):
                commands.append(command)
                Path(command[-1]).write_bytes(b"proxy")
                return type("Result", (), {"returncode": 0, "stderr": ""})()

            with patch("ingest._run_cancellable", side_effect=fake_ffmpeg), \
                 patch("ingest._media_duration", return_value=40.7407):
                receipts = create_proxies([clip], source, proxies, audio_offset_ms=-230)

            self.assertTrue(receipts[0]["verified"])
            self.assertIn("-af", commands[0])
            self.assertIn(
                "atrim=start=0.230000,asetpts=PTS-STARTPTS,apad=whole_dur=40.740700,atrim=end=40.740700",
                commands[0],
            )
            self.assertNotIn("-shortest", commands[0])

    def test_run_cancellable_drains_large_stdout_and_stderr_without_pipe_deadlock(self):
        import sys
        from ingest import _run_cancellable

        # Emit 320 KB to stdout AND 320 KB to stderr (5x the 64 KB macOS pipe buffer).
        script = (
            "import sys; "
            "sys.stdout.write('O' * (320 * 1024)); sys.stdout.flush(); "
            "sys.stderr.write('E' * (320 * 1024)); sys.stderr.flush()"
        )
        t0 = time.monotonic()
        result = _run_cancellable([sys.executable, "-c", script])
        elapsed = time.monotonic() - t0
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stdout), 320 * 1024)
        self.assertEqual(len(result.stderr), 320 * 1024)
        self.assertLess(elapsed, 5.0)

    def test_run_cancellable_cancels_quickly_while_child_blasts_stderr(self):
        import sys
        from ingest import _run_cancellable

        cancel = threading.Event()
        script = (
            "import sys, time\n"
            "for _ in range(100):\n"
            "    sys.stderr.write('X' * 8192)\n"
            "    sys.stderr.flush()\n"
            "    time.sleep(0.05)\n"
        )
        timer = threading.Timer(0.15, cancel.set)
        timer.start()
        t0 = time.monotonic()
        try:
            with self.assertRaises(OperationCancelled):
                _run_cancellable([sys.executable, "-c", script], cancel_event=cancel)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - t0, 2.5)

    def test_copy_verified_cleans_up_partial_on_oserror_and_replace_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            clip = src / "big.mov"
            clip.write_bytes(b"master-data" * 512)

            # 1. OSError during fsync must clean up .partial
            with patch("ingest.os.fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    copy_verified([clip], src, dst)
            self.assertFalse((dst / ".big.mov.partial").exists())
            self.assertFalse((dst / "big.mov").exists())

            # 2. OSError during final atomic replace must clean up .partial
            with patch.object(Path, "replace", side_effect=OSError("I/O error")):
                with self.assertRaises(OSError):
                    copy_verified([clip], src, dst)
            self.assertFalse((dst / ".big.mov.partial").exists())
            self.assertFalse((dst / "big.mov").exists())

    def test_create_proxies_cleans_up_partial_on_unexpected_oserror(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            proxies = root / "proxies"
            src.mkdir()
            clip = src / "camera.mov"
            clip.write_bytes(b"master")

            def crashing_ffmpeg(command, **_kwargs):
                Path(command[-1]).write_bytes(b"half-encoded-proxy")
                raise OSError("ENOSPC while launching fallback ffmpeg")

            with patch("ingest._run_cancellable", side_effect=crashing_ffmpeg):
                with self.assertRaises(OSError):
                    create_proxies([clip], src, proxies)
            self.assertFalse((proxies / ".camera_PROXY.partial.mp4").exists())
            self.assertFalse((proxies / "camera_PROXY.mp4").exists())

    def test_copy_verified_and_create_proxies_reject_unmounted_volumes_path(self):
        from ingest import is_volume_mounted, volume_mount_root

        # Dot-dot traversal inside /Volumes must never treat ".." as a mounted volume name.
        self.assertEqual(volume_mount_root(Path("/Volumes/specialized2026/..")), Path("/Volumes"))
        self.assertFalse(is_volume_mounted(Path("/Volumes/specialized2026/..")))
        self.assertIsNone(volume_mount_root(Path("/Volumes/..")))

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            src.mkdir()
            clip = src / "clip.mov"
            clip.write_bytes(b"payload")
            stale_volume_dest = Path("/Volumes/studioos_unmounted_test_vol/Studio Recordings")
            with patch("ingest.os.path.ismount", return_value=False), \
                 patch.object(Path, "mkdir", side_effect=AssertionError("must never mkdir on unmounted /Volumes path")):
                with self.assertRaisesRegex(OSError, "not mounted"):
                    copy_verified([clip], src, stale_volume_dest)
                with self.assertRaisesRegex(OSError, "not mounted"):
                    create_proxies([clip], src, stale_volume_dest)

            # Mid-batch unmount between file 1 and file 2 must stop BEFORE creating file 2's directory!
            clip2 = src / "sub" / "clip2.mov"
            clip2.parent.mkdir()
            clip2.write_bytes(b"payload2")
            dst = root / "dst"
            mount_calls = {"count": 0}

            def unmount_after_first_file(_path: Path) -> bool:
                mount_calls["count"] += 1
                # Call 1: entry check, Call 2: file 1 loop check, Call 3: file 2 loop check -> unmounted!
                return mount_calls["count"] <= 2

            with patch("ingest.is_volume_mounted", side_effect=unmount_after_first_file):
                with self.assertRaisesRegex(OSError, "not mounted"):
                    copy_verified([clip, clip2], src, dst)
            self.assertTrue((dst / "clip.mov").is_file())
            self.assertFalse((dst / "sub").exists(), "Mid-batch unmount must not mkdir subdirectory for next file")


if __name__ == "__main__":
    unittest.main()
