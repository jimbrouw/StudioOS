import copy
import io
import json
from pathlib import Path
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import bridge
from recording_browser import RecordingBrowser


class FakeSony:
    def __init__(self, camera):
        self.camera = camera
        self.files = [self.entry("slot1/clip", "C0001.MP4")]
        self.downloads = []
        self.failure = None

    @staticmethod
    def entry(key, name):
        return {"sourceKey": key, "fileName": name, "sizeBytes": 4, "slot": 1,
                "dateLocal": "2026-11-19T09:05:36", "type": "Master", "method": "remote"}

    def inventory(self, camera):
        if self.failure:
            raise RuntimeError(self.failure)
        return {"ok": True, "camera": self.camera["id"], "mac": self.camera["mac"],
                "files": copy.deepcopy(self.files), "errors": [], "completeCardImage": False}

    def download(self, camera, entry, directory, progress):
        self.downloads.append((camera["id"], entry["sourceKey"]))
        (directory / "payload.part").write_bytes(b"data" if self.failure != "size" else b"x")
        progress(4)
        if self.failure == "interrupted":
            raise RuntimeError("transfer interrupted")


class RecordingBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.camera = {"id": "fx30-b", "mac": "9C:69:D3:21:76:61", "ingestFolder": self.temporary.name}
        self.backend = FakeSony(self.camera)
        self.manager = RecordingBrowser(self.backend, disk_usage=lambda p: SimpleNamespace(free=10**12))

    def catalog(self):
        return self.manager.inventory(self.camera)

    def download(self, catalog):
        return self.manager.download(self.camera, catalog["catalogId"], [f["id"] for f in catalog["files"]])

    def test_inventory_is_read_only_and_reports_sizes_without_camera_hash_claim(self):
        catalog = self.catalog()
        self.assertEqual(catalog["totalBytes"], 4)
        self.assertFalse(catalog["completeCardImage"])
        self.assertEqual(list(Path(self.temporary.name).iterdir()), [])
        self.assertEqual(self.backend.downloads, [])

    def test_enumeration_failure_does_not_publish_a_ready_catalog(self):
        self.backend.failure = "enumeration failed"
        with self.assertRaisesRegex(RuntimeError, "enumeration"):
            self.catalog()
        self.assertEqual(self.manager.catalogs, {})

    def test_partial_catalog_retains_explicit_coverage_errors(self):
        original = self.backend.inventory
        self.backend.inventory = lambda camera: {**original(camera), "errors": ["slot 2 inaccessible"]}
        self.assertEqual(self.catalog()["errors"], ["slot 2 inaccessible"])

    def test_wrong_camera_identity_is_rejected(self):
        self.backend.camera = {"id": "fx30-a", "mac": "00:00:00:00:00:00"}
        with self.assertRaisesRegex(ValueError, "identity"):
            self.catalog()

    def test_ambiguous_source_identity_fails_closed(self):
        self.backend.files *= 2
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.catalog()

    def test_unsafe_source_filename_is_rejected(self):
        self.backend.files[0]["fileName"] = "../escape.MP4"
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.catalog()

    def test_unknown_selection_and_changed_catalog_cannot_download(self):
        catalog = self.catalog()
        for catalog_id, ids in [("stale", [catalog["files"][0]["id"]]), (catalog["catalogId"], ["unknown"])]:
            with self.assertRaises(ValueError):
                self.manager.selection(self.camera, catalog_id, ids)
        self.assertFalse(self.backend.downloads)

    def test_free_space_includes_minimum_margin(self):
        catalog = self.catalog()
        self.manager.disk_usage = lambda p: SimpleNamespace(free=4)
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            self.download(catalog)
        self.assertFalse(self.backend.downloads)

    def test_only_selected_file_is_downloaded(self):
        self.backend.files.append(FakeSony.entry("slot2/other", "C0002.MP4"))
        catalog = self.catalog()
        result = self.manager.download(self.camera, catalog["catalogId"], [catalog["files"][1]["id"]])
        self.assertTrue(result["ok"])
        self.assertEqual(self.backend.downloads, [("fx30-b", "slot2/other")])

    def test_duplicate_names_have_distinct_destinations(self):
        self.backend.files.append(FakeSony.entry("slot2/clip", "C0001.MP4"))
        result = self.download(self.catalog())
        self.assertTrue(result["ok"])
        manifest = json.loads(Path(result["manifest"]).read_text())
        paths = [x["destination"] for x in manifest["files"].values()]
        self.assertEqual(len(set(paths)), 2)
        self.assertTrue(all(Path(p).read_bytes() == b"data" for p in paths))

    def test_size_mismatch_never_finalizes(self):
        catalog = self.catalog()
        self.backend.failure = "size"
        result = self.download(catalog)
        self.assertFalse(result["ok"])
        self.assertFalse(list(Path(self.temporary.name).rglob("C0001.MP4")))
        self.assertEqual(self.manager.snapshot()["fx30-b"]["status"], "partial-failure")

    def test_interrupted_transfer_keeps_partial_and_can_retry(self):
        catalog = self.catalog()
        self.backend.failure = "interrupted"
        result = self.download(catalog)
        self.assertFalse(result["ok"])
        self.assertTrue(list(Path(self.temporary.name).rglob("payload.part")))
        self.backend.failure = None
        self.assertTrue(self.download(catalog)["ok"])

    def test_resume_skips_only_size_and_checksum_verified_file(self):
        catalog = self.catalog()
        result = self.download(catalog)
        self.assertTrue(self.download(catalog)["ok"])
        self.assertEqual(len(self.backend.downloads), 1)
        manifest = json.loads(Path(result["manifest"]).read_text())
        file = Path(next(iter(manifest["files"].values()))["destination"])
        file.write_bytes(b"evil")  # equal size is insufficient for resume
        self.assertFalse(self.download(catalog)["ok"])
        self.assertEqual(file.read_bytes(), b"evil")
        self.assertEqual(len(self.backend.downloads), 1)

    def test_existing_unverified_file_is_never_overwritten(self):
        catalog = self.catalog()
        entry = catalog["files"][0]
        target = Path(self.temporary.name) / "Selected recordings" / entry["id"] / entry["fileName"]
        target.parent.mkdir(parents=True)
        target.write_bytes(b"keep")
        self.assertFalse(self.download(catalog)["ok"])
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertFalse(self.backend.downloads)

    def test_resume_space_excludes_verified_files(self):
        catalog = self.catalog()
        self.assertTrue(self.download(catalog)["ok"])
        self.manager.disk_usage = lambda p: SimpleNamespace(free=1024**3)
        self.assertTrue(self.download(catalog)["ok"])
        self.assertEqual(len(self.backend.downloads), 1)

    def test_cleanup_failure_keeps_verified_receipt_resumable(self):
        catalog = self.catalog()
        original = Path.unlink
        def fail_partial(path, *args, **kwargs):
            if path.name == "payload.part":
                raise OSError("cleanup held")
            return original(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail_partial):
            result = self.download(catalog)
        self.assertTrue(result["ok"])
        receipt = json.loads(Path(result["manifest"]).read_text())
        self.assertEqual(next(iter(receipt["files"].values()))["status"], "verified")
        self.assertTrue(self.download(catalog)["ok"])
        self.assertEqual(len(self.backend.downloads), 1)

    def test_interruption_persists_later_selected_sources_as_pending(self):
        self.backend.files.append(FakeSony.entry("slot2/other", "C0002.MP4"))
        catalog = self.catalog()
        self.backend.failure = "interrupted"
        result = self.download(catalog)
        receipt = json.loads(Path(result["manifest"]).read_text())
        self.assertEqual(len(receipt["files"]), 2)
        self.assertEqual([x["status"] for x in receipt["files"].values()], ["failed", "pending"])
        self.assertEqual(len(receipt["lastSelection"]["selectedIds"]), 2)


class BrowserBridgeTests(unittest.TestCase):
    def setUp(self):
        self.previous = copy.deepcopy(bridge.STATE)
        self.addCleanup(self.restore)
        bridge.STATE.update(recording=False, ingest_running=False, record_action_running=False, browser_running=False)
        self.camera = {"id": "fx30-b", "mac": "9C:69:D3:21:76:61", "enabled": True, "ingestFolder": "/tmp/CAMERA 2"}
        self.config = {"cameras": [self.camera], "modeSwitchDelaySeconds": 0}

    def restore(self):
        bridge.STATE.clear()
        bridge.STATE.update(self.previous)

    def handler(self, path, body=None):
        handler = object.__new__(bridge.BridgeHandler)
        handler.path = path
        handler.command = "POST"
        handler.client_address = ("127.0.0.1", 1234)
        handler.config = self.config
        raw = json.dumps(body or {}).encode()
        handler.headers = {"Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        return handler

    @patch("bridge.json_response")
    def test_all_mutating_routes_reject_browser_reservation(self, response):
        bridge.STATE["browser_running"] = True
        for path in ["start", "stop", "ingest", "warm", "recover-master", "format-card", "cleanup-delete", "cleanup-delete-all", "card-status"]:
            self.handler("/record/" + path).route()
            self.assertEqual(response.call_args.args[1], 409, path)

    @patch("bridge.json_response")
    def test_busy_recording_rejects_inventory(self, response):
        bridge.STATE["recording"] = True
        with patch("bridge.Thread") as thread:
            self.handler("/record/recordings/inventory", {"cameraId": "fx30-b"}).route()
        self.assertEqual(response.call_args.args[1], 409)
        thread.assert_not_called()

    @patch("bridge.json_response")
    def test_busy_session_gate_rejects_without_queuing(self, response):
        entered, release = Event(), Event()
        def hold():
            with bridge.CAMERA_SESSION_LOCK:
                entered.set()
                release.wait(3)
        worker = Thread(target=hold)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.handler("/record/start").route()
            self.assertEqual(response.call_args.args[1], 409)
        finally:
            release.set()
            worker.join(3)

    def test_warm_restore_runs_for_target_only_on_enumeration_failure(self):
        controller = MagicMock()
        controller.proc.poll.return_value = None
        manager = MagicMock()
        manager.inventory.side_effect = RuntimeError("enumeration failure")
        with patch("bridge.recording_browser", return_value=manager), patch("bridge.existing_warm_controller", return_value=controller) as lookup:
            bridge.STATE["browser_running"] = True
            bridge.run_browser_job(self.config, self.camera, "inventory")
        lookup.assert_called_once_with("fx30-b")
        controller.stop.assert_called_once()
        controller.start.assert_called_once()
        self.assertFalse(bridge.STATE["browser_running"])
        manager.backend.idle.assert_called_once_with(self.camera)

    def test_failed_idle_prevents_inventory_and_restores_target(self):
        controller = MagicMock()
        controller.proc.poll.return_value = None
        manager = MagicMock()
        manager.backend.idle.side_effect = RuntimeError("busy")
        with patch("bridge.recording_browser", return_value=manager), patch("bridge.existing_warm_controller", return_value=controller):
            bridge.run_browser_job(self.config, self.camera, "inventory")
        manager.inventory.assert_not_called()
        controller.start.assert_called_once()

    def test_restoration_failure_is_visible(self):
        controller = MagicMock()
        controller.proc.poll.return_value = None
        controller.start.return_value = False
        manager = MagicMock()
        with patch("bridge.recording_browser", return_value=manager), patch("bridge.existing_warm_controller", return_value=controller):
            bridge.run_browser_job(self.config, self.camera, "inventory")
        self.assertIn("warm-restore-failed", [call.kwargs.get("status") for call in manager.update.call_args_list])

    @patch("bridge.Thread")
    def test_native_ftp_cannot_start_during_selected_download(self, thread):
        bridge.STATE["browser_running"] = True
        self.assertFalse(bridge.start_native_ftp_ingest({"nativeFtp": {"enabled": True}}, 0))
        thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
