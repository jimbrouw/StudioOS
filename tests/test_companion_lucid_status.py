import unittest

import companion_lucid_status as lucid


def status(summary_state="complete", job_id="old", recording=False, post_state="complete"):
    return {
        "recording": recording,
        "postRecord": {"state": post_state},
        "postRecordSummary": {"state": summary_state, "jobId": job_id},
    }


class LucidStatusTests(unittest.TestCase):
    def test_full_take_goes_amber_until_new_job_completes(self):
        phase, _, state = lucid.evaluate(status(), {}, 0)
        self.assertEqual(phase, "ready")

        phase, _, state = lucid.evaluate(status(recording=True, summary_state="recording"), state, 10)
        self.assertEqual(phase, "recording")

        # STOP pressed: stale previous "complete" must not turn the button green.
        phase, detail, state = lucid.evaluate(status(), state, 70)
        self.assertEqual((phase, detail[0]), ("wait", "STOPPING"))

        phase, detail, state = lucid.evaluate(
            status("running", post_state="copying_masters"), state, 80
        )
        self.assertEqual((phase, detail[0]), ("wait", "MASTERS"))

        phase, detail, state = lucid.evaluate(status(job_id="new"), state, 250)
        self.assertEqual((phase, detail), ("done", ["RECORD OK", "TOOK 03:00"]))

        phase, detail, _ = lucid.evaluate(status(job_id="new"), state, 300)
        self.assertEqual((phase, detail), ("ready", ["READY", "LAST 03:00"]))

    def test_failed_delivery_is_red(self):
        _, _, state = lucid.evaluate(status(recording=True), {}, 0)
        phase, _, state = lucid.evaluate(status("attention", job_id="new", post_state="failed"), state, 30)
        self.assertEqual(phase, "failed")

    def test_stop_without_delivery_job_times_out_red(self):
        _, _, state = lucid.evaluate(status(recording=True), {}, 0)
        _, _, state = lucid.evaluate(status(), state, 10)
        phase, _, _ = lucid.evaluate(status(), state, 10 + lucid.NO_JOB_TIMEOUT_SECONDS + 1)
        self.assertEqual(phase, "failed")

    def test_service_gap_while_pending_stays_amber(self):
        _, _, state = lucid.evaluate(status(recording=True), {}, 0)
        _, _, state = lucid.evaluate(status(), state, 10)
        self.assertEqual(lucid.evaluate(None, state, 20)[0], "wait")
        self.assertEqual(lucid.evaluate(None, {}, 20)[0], "offline")

    def test_delivery_already_running_when_watcher_starts(self):
        phase, _, state = lucid.evaluate(status("running", post_state="copying_proxies"), {}, 5)
        self.assertEqual(phase, "wait")
        self.assertEqual(lucid.evaluate(status(job_id="new"), state, 65)[0], "done")


if __name__ == "__main__":
    unittest.main()
