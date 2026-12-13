import json
from pathlib import Path
import tempfile
from unittest.mock import Mock
import unittest

from scripts import release_guard as guard


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.live = self.root / "current"
        self.stage = self.root / "staged"
        for path, value in [(self.live, "previous"), (self.stage, "candidate")]:
            path.mkdir()
            (path / "version").write_text(value)
            (path / "release.json").write_text(json.dumps({"revision": value}))
        self.state = self.root / "State"
        self.state.mkdir()
        (self.state / "journal").write_text("original")
        for item in ("Config", "LaunchAgents", "Companion"):
            (self.root / item).mkdir()
            (self.root / item / "file").write_text(item)
        self.idle = dict(ok=True, stale=False, recording=False, writerProtected=False,
                         postRecord={"state": "complete"}, studioOrchestrator=dict(
                             state="standby", maintenance=True, partialRecording=False,
                             criticalError=None, reconciliationRequired=False, camerasStarted=False,
                             rodecasterMidiActive=False, midi={"state": "idle"}))
        self.lease = Mock(return_value=True)
        self.check = Mock(return_value=self.idle)
        self.report = dict(revision="candidate", v4=True, studio=True, fx30=True, companion=True,
                           meters=True, networkVolume=True, hardwareReady=True, signature=True,
                           configPreserved=True, jobsPreserved=True)
        self.health = Mock(return_value=self.report)
        self.verify = Mock(return_value=True)

    def exercise(self, **kwargs):
        return guard.rehearse(self.root, self.verify, self.check, self.lease, self.health, **kwargs)

    def test_precheck(self):
        for data in [None, {}, "bad", {**self.idle, "recording": True}, {**self.idle, "stale": True},
                     {**self.idle, "postRecord": {"state": "deferred"}}, {**self.idle, "writerProtected": True}]:
            self.check.return_value = data
            with self.assertRaises(ValueError):
                self.exercise()
        self.check.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.exercise()
        self.assertEqual((self.live / "version").read_text(), "previous")

    def test_failed_signature_and_lost_reservation(self):
        self.verify.return_value = False
        with self.assertRaises(ValueError):
            self.exercise()
        self.verify.return_value = True
        self.lease.side_effect = [True, False]
        with self.assertRaises(ValueError):
            self.exercise()
        self.assertEqual((self.live / "version").read_text(), "previous")

    def test_failed_start_preserves_newer_journal(self):
        def start(path):
            if (path / "version").read_text() == "candidate":
                (self.state / "journal").write_text("unknown")
                return False
            return dict(self.report, revision="previous")
        self.health.side_effect = start
        with self.assertRaises(RuntimeError):
            self.exercise()
        self.assertEqual((self.live / "version").read_text(), "previous")
        self.assertEqual((self.state / "journal").read_text(), "unknown")
        self.assertEqual(self.health.call_count, 2)
        self.assertEqual((self.root / "Config/file").read_text(), "Config")

    def test_success_and_inventory(self):
        self.exercise()
        self.assertEqual((self.live / "version").read_text(), "candidate")
        self.assertEqual((self.root / "StudioOS-backups/previous/State/journal").read_text(), "original")
        self.assertEqual(self.check.call_count, 2)

    def test_first_install_needs_positive_absence(self):
        self.live.rename(self.root / "uninstalled")
        with self.assertRaises(ValueError):
            self.exercise()
        with self.assertRaises(ValueError):
            self.exercise(first_install=True)
        for item in ("State", "Config", "LaunchAgents", "Companion"):
            (self.root / item).rename(self.root / ("old-" + item))
        self.exercise(first_install=True)
        self.assertEqual((self.live / "version").read_text(), "candidate")

    def test_health_needs_more_than_http(self):
        self.assertFalse(guard.healthy({"ok": True}, "candidate"))
        for key in self.report:
            self.assertFalse(guard.healthy(dict(self.report, **{key: False}), "candidate"))

    def test_manifest_and_signer(self):
        with self.assertRaises(ValueError):
            guard.validate_release(self.stage, "a"*40)
        with self.assertRaises(ValueError):
            guard.require_identity("ADHOC", "com.buildstudio.studioos.v4service", guard.V4)
        with self.assertRaises(ValueError):
            guard.require_identity(guard.PIN, "other", guard.V4)
        guard.require_identity(guard.PIN, guard.APPS[guard.V4], guard.V4)
