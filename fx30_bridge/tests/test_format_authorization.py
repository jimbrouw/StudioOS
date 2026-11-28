import unittest
from unittest.mock import patch

import bridge


class FormatAuthorizationTests(unittest.TestCase):
    @patch("bridge.camera_card_backup_verified", return_value=(True, None))
    def test_verified_backup_is_authorized(self, _verified):
        authorized, failure = bridge.camera_card_format_backup_authorized(
            {}, "fx30-a", 1, {}
        )

        self.assertTrue(authorized)
        self.assertIsNone(failure)

    @patch(
        "bridge.camera_card_backup_verified",
        return_value=(False, "No verified camera-card backups are recorded."),
    )
    def test_missing_backup_requires_exact_camera_specific_override(self, _verified):
        authorized, failure = bridge.camera_card_format_backup_authorized(
            {},
            "fx30-b",
            1,
            {"backupOverrideAcknowledgment": "ERASE FX30-A SLOT 1 WITHOUT VERIFIED BACKUP"},
        )

        self.assertFalse(authorized)
        self.assertTrue(failure["requiresBackupOverride"])

    @patch(
        "bridge.camera_card_backup_verified",
        return_value=(False, "No verified camera-card backups are recorded."),
    )
    def test_exact_camera_specific_override_is_authorized(self, _verified):
        authorized, failure = bridge.camera_card_format_backup_authorized(
            {},
            "fx30-b",
            1,
            {"backupOverrideAcknowledgment": "ERASE FX30-B SLOT 1 WITHOUT VERIFIED BACKUP"},
        )

        self.assertTrue(authorized)
        self.assertIsNone(failure)


if __name__ == "__main__":
    unittest.main()
