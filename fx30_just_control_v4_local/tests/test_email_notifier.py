import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from email_notifier import EmailNotifier, _resolve_email_config


class EmailNotifierTests(unittest.TestCase):
    def test_disabled_by_default_skips_without_network(self):
        with tempfile.TemporaryDirectory() as temp:
            notifier = EmailNotifier({"email": {"stateFile": str(Path(temp) / "email-state.json")}})
            with patch("email_notifier.send_resend_message") as mock_send:
                result = notifier.notify_post_record_complete("job-1", {"masters": [], "proxiesDelivered": []})
            self.assertTrue(result["skipped"])
            mock_send.assert_not_called()

    def test_inherit_from_fx30_config_merges_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            fx30_cfg = Path(temp) / "fx30-bridge.json"
            fx30_cfg.write_text(json.dumps({
                "email": {
                    "enabled": True,
                    "provider": "resend",
                    "from": "studio@example.com",
                    "to": ["editor@example.com"],
                    "apiKeyEnv": "CUSTOM_RESEND_KEY",
                }
            }), encoding="utf-8")
            merged = _resolve_email_config({
                "enabled": True,
                "inheritFromConfig": str(fx30_cfg),
            })
            self.assertEqual(merged["from"], "studio@example.com")
            self.assertEqual(merged["to"], ["editor@example.com"])
            self.assertEqual(merged["apiKeyEnv"], "CUSTOM_RESEND_KEY")

    def test_completion_email_sends_once_and_deduplicates_job_id(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "v4-email-state.json"
            notifier = EmailNotifier({
                "email": {
                    "enabled": True,
                    "provider": "resend",
                    "from": "studio@example.com",
                    "to": ["editor@example.com"],
                    "stateFile": str(state_path),
                }
            })
            post_result = {
                "masters": [{"verified": True, "destination": "/Volumes/specialized2026/studio/Masters/take_Channel1.mov"}],
                "proxiesDelivered": [{"verified": True, "destination": "/Volumes/specialized2026/studio/Proxies/take_Channel1_PROXY.mp4"}],
                "audioDelivered": [{"verified": True, "destination": "/Volumes/specialized2026/studio/Audio/main_mix.wav"}],
            }
            with patch("email_notifier.send_resend_message", return_value={"ok": True, "provider": "resend"}) as mock_send:
                first = notifier.notify_post_record_complete("job-42", post_result)
                second = notifier.notify_post_record_complete("job-42", post_result)
            self.assertTrue(first["ok"])
            self.assertFalse(first.get("skipped", False))
            self.assertTrue(second["skipped"])
            self.assertEqual(mock_send.call_count, 1)
            subject, text_body, html_body = mock_send.call_args[0][1:4]
            self.assertIn("take_Channel1.mov", subject)
            self.assertIn("Audio Stems (1)", text_body)
            self.assertIn("Audio stems delivered: 1 WAV files", html_body)
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["lastEmailedJobId"], "job-42")

    def test_alert_email_deduplicates_and_clears(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "v4-email-state.json"
            notifier = EmailNotifier({
                "email": {
                    "enabled": True,
                    "provider": "resend",
                    "from": "studio@example.com",
                    "to": ["editor@example.com"],
                    "stateFile": str(state_path),
                }
            })
            with patch("email_notifier.send_resend_message", return_value={"ok": True, "provider": "resend"}) as mock_send:
                first = notifier.notify_alert(
                    "recording-drop",
                    "StudioOS URGENT: Recording interrupted",
                    ["Channel2 stopped recording unexpectedly"],
                )
                second = notifier.notify_alert(
                    "recording-drop",
                    "StudioOS URGENT: Recording interrupted",
                    ["Channel2 stopped recording unexpectedly"],
                )
            self.assertTrue(first["ok"])
            self.assertTrue(second["skipped"])
            self.assertEqual(mock_send.call_count, 1)

            notifier.clear_alert_state()
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("lastAlertFingerprint", persisted)


if __name__ == "__main__":
    unittest.main()
