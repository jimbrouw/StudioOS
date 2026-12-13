import os
import tempfile
import time
import unittest
from pathlib import Path

from retention import prune_verified_local_media


class RetentionTests(unittest.TestCase):
    def _age_file(self, path: Path, age_days: float, now: float) -> None:
        mtime = now - age_days * 86400.0
        os.utime(path, (mtime, mtime))

    def test_prunes_only_old_exact_matched_masters_and_takes(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            dst = root / "lucid_masters"
            audio_dst = root / "lucid_audio"
            (src / "TAKES" / "old_verified").mkdir(parents=True)
            (src / "TAKES" / "old_unmatched").mkdir(parents=True)
            dst.mkdir()
            audio_dst.mkdir()

            old_match = src / "old_match_Channel1.mov"
            old_match.write_bytes(b"A" * 1024)
            (dst / old_match.name).write_bytes(b"A" * 1024)
            self._age_file(old_match, 20, now)

            old_mismatch = src / "old_mismatch_Channel1.mov"
            old_mismatch.write_bytes(b"B" * 1024)
            (dst / old_mismatch.name).write_bytes(b"B" * 512)
            self._age_file(old_mismatch, 20, now)

            old_missing = src / "old_missing_Channel1.mov"
            old_missing.write_bytes(b"C" * 1024)
            self._age_file(old_missing, 20, now)

            recent_match = src / "recent_match_Channel1.mov"
            recent_match.write_bytes(b"D" * 1024)
            (dst / recent_match.name).write_bytes(b"D" * 1024)
            self._age_file(recent_match, 2, now)

            verified_wav = src / "TAKES" / "old_verified" / "main_mix.wav"
            verified_wav.write_bytes(b"W" * 512)
            (audio_dst / "old_verified").mkdir()
            (audio_dst / "old_verified" / "main_mix.wav").write_bytes(b"W" * 512)
            self._age_file(verified_wav, 20, now)

            unmatched_wav = src / "TAKES" / "old_unmatched" / "main_mix.wav"
            unmatched_wav.write_bytes(b"U" * 512)
            self._age_file(unmatched_wav, 20, now)

            dry = prune_verified_local_media(src, dst, audio_delivery_root=audio_dst, retain_days=14, dry_run=True, now=now)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dryRun"])
            self.assertEqual(len(dry["deletedMasters"]), 1)
            self.assertEqual(len(dry["deletedTakeDirs"]), 1)
            self.assertTrue(old_match.exists())
            self.assertTrue(verified_wav.exists())

            real = prune_verified_local_media(src, dst, audio_delivery_root=audio_dst, retain_days=14, dry_run=False, now=now, verify_durable=lambda f, d: f.read_bytes() == d.read_bytes())
            self.assertTrue(real["ok"])
            self.assertFalse(old_match.exists())
            self.assertFalse((src / "TAKES" / "old_verified").exists())
            # Must preserve mismatched, missing, recent, and unmatched takes!
            self.assertTrue(old_mismatch.exists())
            self.assertTrue(old_missing.exists())
            self.assertTrue(recent_match.exists())
            self.assertTrue(unmatched_wav.exists())
            self.assertEqual(real["freedBytes"], 1024 + 512)

    def test_refuses_when_source_and_delivery_are_same_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = prune_verified_local_media(root, root, retain_days=0)
            self.assertFalse(result["ok"])
            self.assertIn("same directory", result["error"])

    def test_recent_only_files_skip_cloud_delivery_scan_completely(self):
        from unittest.mock import patch

        now = time.time()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "src"
            dst = root / "lucid"
            src.mkdir()
            dst.mkdir()
            recent = src / "recent_Channel1.mov"
            recent.write_bytes(b"R" * 1024)
            self._age_file(recent, 1, now)
            with patch("retention.identity") as mock_scan:
                result = prune_verified_local_media(src, dst, retain_days=14, dry_run=True, now=now)
            self.assertTrue(result["ok"])
            self.assertEqual(result["skippedRecent"], 1)
            mock_scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
