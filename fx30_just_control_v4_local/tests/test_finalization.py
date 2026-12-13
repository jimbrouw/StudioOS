import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from storage_manager import StorageManager
from studio_orchestrator import StudioOrchestrator
from test_v3_bridge import bridge_with, StopApi
from v4_bridge import Bridge


class Finalization(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.cfg = {"storagePolicy": {"stateFile": str(self.root / "state.json")}}
        self.paths = [self.root / f"Channel{i}.mov" for i in range(1, 4)]
        self.b = self.open()

    def open(self):
        b = bridge_with(StopApi())
        b.storage_manager = StorageManager(self.cfg)
        b.auto_post_record = True
        b.source_root = self.root
        b.extensions = {".mov"}
        b.post_queue = queue.Queue()
        b.post_cancel_event = threading.Event()
        b.stable_seconds = .01
        b.settle_timeout_seconds = .75
        b.take_id = "current"
        b.take_manifest = b.requested_names
        b.channel_paths = {p.stem: [str(p)] for p in self.paths}
        b.audio_backup = MagicMock()
        b.audio_backup.status.return_value = {"recording": False}
        b.orchestrator = StudioOrchestrator(b)
        if hasattr(b, "_restore_jobs"):
            b._restore_jobs()
        return b

    def test_queued_restart_and_deferred(self):
        b = self.b
        b._queue_post_record(time.time() - 1, time.time(), session_files=self.paths, defer_upload=True)
        self.assertTrue(b.orchestrator._is_just_in_protected())
        fresh = self.open()
        job = fresh.post_queue.get_nowait()
        self.assertTrue(fresh.orchestrator._is_just_in_protected())
        for path in self.paths[:2]:
            path.write_bytes(b"movie")
        late = threading.Timer(.1, self.paths[2].write_bytes, args=(b"late",))
        late.start()
        try:
            fresh._process_post_job(job)
        finally:
            late.join()
        self.assertFalse(fresh.orchestrator._is_just_in_protected())
        again = self.open()
        self.assertTrue(again.post_queue.empty())
        self.assertEqual(again.post_status["state"], "deferred")
        again.retry_failed_post_record()
        self.assertEqual(again.post_queue.get_nowait()["files"], self.paths)

    def test_pending_legacy_job_is_protected(self):
        self.b.storage_manager.update_state_key("postRecordVerification", {"state": "running", "jobId": "old"})
        self.assertTrue(self.open().orchestrator._is_just_in_protected())

    def test_missing_writer_never_releases(self):
        b = self.b
        b._queue_post_record(time.time() - 1, time.time(), session_files=self.paths)
        with self.assertRaises(RuntimeError):
            b._process_post_job(b.post_queue.get_nowait())
        self.assertTrue(self.open().orchestrator._is_just_in_protected())

    def test_changed_pid_is_never_killed(self):
        o = self.b.orchestrator
        with patch.object(o, "_inspect_just_in_process", side_effect=[
            {"running": True, "pids": [11]}, {"running": True, "pids": [12]}]), \
             patch.object(o, "_writers_idle", return_value=True), patch("studio_orchestrator.subprocess.run"), \
             patch("studio_orchestrator.os.kill") as kill:
            self.assertFalse(o._quit_just_in(force_after_seconds=0)["ok"])
            kill.assert_not_called()

    def test_cancel_before_closure_and_resume(self):
        b = self.b
        b._queue_post_record(time.time() - 1, time.time(), session_files=self.paths)
        for path in self.paths:
            path.write_bytes(b"movie")
        b.cancel_post_record()
        fresh = self.open()
        self.assertTrue(fresh.orchestrator._is_just_in_protected())
        self.assertTrue(fresh.post_queue.empty())
        fresh.retry_failed_post_record()
        job = fresh.post_queue.get_nowait()
        self.assertEqual(fresh._settle_writers(job), self.paths)
        self.assertFalse(fresh.orchestrator._is_just_in_protected())
