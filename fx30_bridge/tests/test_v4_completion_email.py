import unittest
from unittest.mock import patch

import bridge


def completed_status(destination_root="/Volumes/specialized2026/studio/Studio Recordings"):
    return {
        "localOnly": False,
        "delivery": {"provider": "LucidLink"},
        "postRecordSummary": {
            "state": "complete",
            "allChecksPassed": True,
            "jobId": "job-1",
        },
        "lastResult": {
            "state": "complete",
            "jobId": "job-1",
            "masters": [{
                "verified": True,
                "destination": f"{destination_root}/Just-In Masters/take.mov",
            }],
            "proxiesDelivered": [{
                "verified": True,
                "destination": f"{destination_root}/Just-In Proxies/take_PROXY.mp4",
            }],
        },
    }


class V4CompletionEmailTests(unittest.TestCase):
    def test_accepts_verified_lucidlink_receipts(self):
        job_id, delivered = bridge.v4_completion_email_items(completed_status())

        self.assertEqual(job_id, "job-1")
        self.assertEqual(len(delivered), 2)
        self.assertTrue(all(item["workflow"] == "studioos" for item in delivered))

    def test_rejects_local_receipts(self):
        self.assertIsNone(
            bridge.v4_completion_email_items(completed_status("/Users/podcaststudio/Documents"))
        )

    def test_studioos_email_uses_delivery_folder_route(self):
        _, delivered = bridge.v4_completion_email_items(completed_status())
        subject, body, html_body, _ = bridge.email_subject_and_body(
            {"studioUrl": "http://192.168.0.100:3030"}, delivered
        )

        self.assertIn("StudioOS recording ready", subject)
        self.assertIn("Just-In Masters", body)
        self.assertIn("https://app.lucidlink.com/", html_body)
        self.assertNotIn("192.168.0.100", html_body)
        self.assertIn("Open in LucidLink", html_body)
        self.assertIn("studio / Studio Recordings", html_body)

    def test_error_alert_is_stable_for_repeated_failure_status(self):
        status = {
            "apiReachable": True,
            "channels": [{"name": "Channel2", "error": "audio input missing"}],
            "postRecord": {"state": "failed", "jobId": "job-2", "error": "proxy has no audio"},
            "postRecordSummary": {
                "state": "attention",
                "allChecksPassed": False,
                "jobId": "job-2",
                "detail": "Video or audio verification failed",
            },
        }

        first = bridge.v4_error_email_alert(status)
        second = bridge.v4_error_email_alert(status)

        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(first["jobId"], "job-2")
        self.assertIn("Channel2: audio input missing", first["body"])
        self.assertIn("proxy has no audio", first["body"])

    def test_healthy_status_has_no_error_alert(self):
        self.assertIsNone(bridge.v4_error_email_alert(completed_status()))

    @patch("bridge.send_resend_message", return_value={"ok": True, "provider": "resend"})
    def test_error_alert_uses_resend_provider(self, send_message):
        alert = bridge.v4_error_email_alert({"apiReachable": False, "error": "connection refused"})

        result = bridge.send_v4_error_email(
            {"email": {"enabled": True, "provider": "resend"}},
            alert,
        )

        self.assertTrue(result["ok"])
        send_message.assert_called_once()
        self.assertIn("Just In video/audio error", send_message.call_args.args[1])

    def test_v4_email_watcher_is_disabled_by_default_in_fx30_bridge(self):
        source = bridge.Path(bridge.__file__).read_text(encoding="utf-8")
        self.assertNotIn("watch_v4_completion_email", source)
        self.assertNotIn("send_ingest_email(", source)


if __name__ == "__main__":
    unittest.main()