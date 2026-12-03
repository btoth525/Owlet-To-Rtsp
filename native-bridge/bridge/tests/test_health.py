"""The health report: plain problems from what the bridge already knows."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("TMPDIR", tempfile.mkdtemp())
import config_store as cs  # noqa: E402
import health  # noqa: E402

NOW = 1_800_000_000.0


def wd(alive=True, stalled_since=None, updated=NOW - 5):
    return {"updated": updated,
            "cameras": {"owlet": {"alive": alive, "last_alive": NOW - 5,
                                  "stalled_since": stalled_since, "producer_restarts": 0}}}


def pump(filling=False, filling_for=0, updated=NOW - 2):
    return {"updated": updated, "filling": filling, "filling_for": filling_for,
            "real_frames": 100, "silent_frames": 3, "fills": 1}


def streams(used=0):
    out = {"owlet": {"consumers": []}}
    for i, sp in enumerate(cs.spare_names("owlet")):
        out[sp] = {"consumers": [] if i < used else None}
    return out


class CameraReportTests(unittest.TestCase):
    def setUp(self):
        self._spares = cs.SPARE_STREAMS
        cs.SPARE_STREAMS = 8

    def tearDown(self):
        cs.SPARE_STREAMS = self._spares

    def test_no_spares_configured_is_not_a_problem(self):
        cs.SPARE_STREAMS = 0
        r = self.rep(streams={"owlet": {"consumers": []}})
        self.assertTrue(r["ok"], r["problems"])
        self.assertIsNone(r["spares_left"])

    def rep(self, **kw):
        args = dict(watchdog=wd(), pump=pump(), readers=1, streams=streams(), now=NOW)
        args.update(kw)
        return health.camera_report("owlet", **args)

    def test_all_good(self):
        r = self.rep()
        self.assertTrue(r["ok"], r["problems"])
        self.assertTrue(r["audio"]["camera_sound"])
        self.assertEqual(r["spares_left"], cs.SPARE_STREAMS)

    def test_short_fill_is_normal_long_fill_is_a_problem(self):
        self.assertTrue(self.rep(pump=pump(filling=True, filling_for=20))["ok"])
        r = self.rep(pump=pump(filling=True, filling_for=health.AUDIO_GRACE + 1))
        self.assertFalse(r["ok"])
        self.assertIn("sound has been missing", r["problems"][0])

    def test_missing_sound_is_not_reported_on_top_of_missing_picture(self):
        r = self.rep(watchdog=wd(alive=False, stalled_since=NOW - 300),
                     pump=pump(filling=True, filling_for=300))
        self.assertEqual(len(r["problems"]), 1)
        self.assertIn("no picture for 300 s", r["problems"][0])

    def test_picture_gets_a_grace_period(self):
        self.assertTrue(self.rep(watchdog=wd(alive=False, stalled_since=NOW - 10))["ok"])

    def test_two_readers(self):
        r = self.rep(readers=2)
        self.assertFalse(r["ok"])
        self.assertIn("2 readers", r["problems"][0])

    def test_dead_pump(self):
        r = self.rep(pump=pump(updated=NOW - 300))
        self.assertIn("audio pump is not running", r["problems"][0])
        self.assertIn("audio pump is not running", self.rep(pump=None)["problems"][0])

    def test_spares_running_low(self):
        self.assertTrue(self.rep(streams=streams(used=cs.SPARE_STREAMS - 3))["ok"])
        r = self.rep(streams=streams(used=cs.SPARE_STREAMS - 2))
        self.assertIn("only 2 spare", r["problems"][0])

    def test_stale_watchdog_claims_nothing(self):
        r = self.rep(watchdog=wd(alive=False, stalled_since=NOW - 900, updated=NOW - 900))
        self.assertIsNone(r["video"]["alive"])


if __name__ == "__main__":
    unittest.main()
