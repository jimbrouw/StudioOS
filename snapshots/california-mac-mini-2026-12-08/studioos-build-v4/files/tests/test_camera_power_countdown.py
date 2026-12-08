import tempfile
import unittest
from pathlib import Path

import camera_power_countdown as countdown


class CameraPowerCountdownTests(unittest.TestCase):
    def test_warming_counts_down_then_becomes_active(self):
        with tempfile.TemporaryDirectory() as directory:
            status_file = Path(directory) / "camera-power.json"
            countdown.write_state("warming", status_file, started_at=100)
            self.assertEqual(countdown.current_status(status_file, now=100), ("warming", "20 SEC"))
            self.assertEqual(countdown.current_status(status_file, now=119), ("warming", "01 SEC"))
            self.assertEqual(countdown.current_status(status_file, now=120), ("active", "ACTIVE"))

    def test_failed_power_on_is_red_state(self):
        with tempfile.TemporaryDirectory() as directory:
            status_file = Path(directory) / "camera-power.json"
            countdown.write_state("failed", status_file, started_at=100)
            self.assertEqual(countdown.current_status(status_file, now=100), ("failed", "POWER FAILED"))


if __name__ == "__main__":
    unittest.main()
