from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from email_notifier import EmailNotifier


def complete(job="job"):
    def receipt(role):
        return {"verified": True, "role": role, "takeId": job, "destination": f"/Volumes/test/{job}/take_{role}.mov"}
    channels = ["Channel1", "Channel2", "Channel3"]
    return {"state": "complete", "ok": True, "jobId": job,
            "masters": [receipt(c) for c in channels],
            "proxiesDelivered": [receipt(c + ".proxy") for c in channels],
            "audioDelivered": [receipt(c) for c in ["main_mix", "mic1", "mic2", "mic3"]]}


class Events(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.config = {"email": {"enabled": True, "stateFile": str(Path(t.name) / "events.json")}}

    @patch("email_notifier.send_resend_message", return_value={"ok": True})
    def test_across_restart(self, send):
        for job in ["A", "B", "A"]:
            EmailNotifier(self.config).notify_post_record_complete(job, complete(job))
        self.assertEqual(send.call_count, 2)

    @patch("email_notifier.send_resend_message", side_effect=TimeoutError("lost response"))
    def test_unknown_is_not_retried(self, send):
        for _ in range(2):
            result = EmailNotifier(self.config).notify_post_record_complete("job", complete())
            self.assertFalse(result["ok"])
            self.assertEqual(result["delivery"], "unknown")
        self.assertEqual(send.call_count, 1)

    @patch("email_notifier.send_resend_message", return_value={"ok": True})
    def test_missing_stem(self, send):
        bad = complete()
        bad["audioDelivered"].pop()
        EmailNotifier(self.config).notify_post_record_complete("job", bad)
        send.assert_not_called()

    def test_timeout_before_or_after_acceptance(self):
        for accepted in (False, True):
            delivered = []

            def provider(*args, **kwargs):
                if accepted:
                    delivered.append(args[1])
                raise TimeoutError("no receipt")

            with patch("email_notifier.send_resend_message", side_effect=provider) as send:
                job = str(accepted)
                for _ in range(2):
                    owner = EmailNotifier(self.config)
                    result = owner.notify_post_record_complete(job, complete(job))
                    self.assertEqual(result["delivery"], "unknown")
                    self.assertTrue(owner.status()["needsReconciliation"])
                self.assertEqual(send.call_count, 1)
                self.assertEqual(len(delivered), int(accepted))
