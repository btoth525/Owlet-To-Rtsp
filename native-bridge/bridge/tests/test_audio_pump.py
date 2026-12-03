"""The audio pump: real frames pass through, silence fills every gap, forever."""
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import audio_pump as ap  # noqa: E402


def frame(payload: bytes) -> bytes:
    """A syntactically valid ADTS frame (camera header) around `payload`."""
    n = 7 + len(payload)
    return bytes([0xFF, 0xF1, 0x6C, 0x40 | (n >> 11), (n >> 3) & 0xFF, ((n & 7) << 5) | 0x1F, 0xFC]) + payload


class SilentFrameTests(unittest.TestCase):
    def test_is_one_whole_adts_frame_with_the_cameras_header(self):
        self.assertEqual(ap.adts_frame_length(ap.SILENT_FRAME[:7]), len(ap.SILENT_FRAME))
        # fff16c40 = MPEG-4 AAC-LC, 8 kHz (index 11), mono: what the camera sends
        self.assertEqual(ap.SILENT_FRAME[:3], bytes.fromhex("fff16c"))
        self.assertEqual(ap.SILENT_FRAME[3] & 0xC0, 0x40)

    def test_frame_helper_round_trips(self):
        f = frame(b"x" * 761)
        self.assertEqual(len(f), 768)                       # the camera's frame size
        self.assertEqual(ap.adts_frame_length(f[:7]), 768)


class SplitterTests(unittest.TestCase):
    def test_whole_frames_in_any_chunking(self):
        frames = [frame(bytes([i]) * (20 + i)) for i in range(12)]
        blob = b"".join(frames)
        for size in (1, 3, 7, 50, 4096):
            sp = ap.AdtsSplitter()
            out = []
            for i in range(0, len(blob), size):
                out += sp.feed(blob[i:i + size])
            self.assertEqual(out, frames, f"chunk size {size}")
            self.assertEqual(sp.dropped, 0)

    def test_resyncs_after_garbage(self):
        sp = ap.AdtsSplitter()
        good = frame(b"abc" * 10)
        out = sp.feed(b"\x00\x01garbage\xff\x00" + good + good)
        self.assertEqual(out, [good, good])
        self.assertGreater(sp.dropped, 0)

    def test_partial_frame_is_held_not_emitted(self):
        sp = ap.AdtsSplitter()
        good = frame(b"z" * 100)
        self.assertEqual(sp.feed(good[:50]), [])
        self.assertEqual(sp.feed(good[50:]), [good])

    def test_buffer_is_bounded(self):
        sp = ap.AdtsSplitter()
        sp.feed(frame(b"q" * 8000)[:20])            # claims 8 kB, never completes
        sp.feed(b"\x00" * (ap.MAX_BUFFER + 10))
        self.assertLessEqual(len(sp.buf), ap.MAX_BUFFER)


class PumpTests(unittest.TestCase):
    def run_pump(self, script, until, tick=ap.TICK):
        """script: {time: bytes arriving at that time}. Returns [(t, bytes)] written."""
        p = ap.Pump(0.0)
        out = []
        steps = int(round(until / tick))
        arrivals = {int(round(t / tick)): d for t, d in script.items()}
        for i in range(steps + 1):
            now = i * tick
            chunk = p.step(now, arrivals.get(i, b""))
            if chunk:
                out.append((now, chunk))
        return p, out

    def test_silence_from_the_first_instant(self):
        p, out = self.run_pump({}, 2.0)
        self.assertEqual(out[0][0], 0.0)
        self.assertTrue(all(c == ap.SILENT_FRAME for _, c in out))
        # one frame per 128 ms: 2 s ≈ 16 frames
        self.assertIn(len(out), (15, 16, 17))
        self.assertTrue(p.filling)

    def test_real_frames_pass_through_untouched_and_stop_the_silence(self):
        real = frame(b"R" * 761)
        script = {round(1.0 + 0.128 * i, 3): real for i in range(20)}
        p, out = self.run_pump(script, 3.5)
        after = [c for t, c in out if t >= 1.0]
        self.assertTrue(all(c == real for c in after), "no silent frame while real audio flows")
        self.assertEqual(p.real_frames, 20)
        self.assertFalse(p.filling)

    def test_a_normal_burst_gap_is_not_patched(self):
        """Healthy delivery is bursty (two frames, then ~250 ms of nothing)."""
        real = frame(b"R" * 761)
        script = {round(0.256 * i, 3): real + real for i in range(1, 12)}
        p, out = self.run_pump(script, 0.256 * 11)
        mixed = [c for t, c in out if t >= 0.256]
        self.assertNotIn(ap.SILENT_FRAME, mixed)
        self.assertEqual(p.fills, 0)

    def test_silence_resumes_after_the_audio_stops(self):
        real = frame(b"R" * 761)
        script = {round(0.128 * i, 3): real for i in range(1, 9)}     # stops at ~1.02 s
        p, out = self.run_pump(script, 4.0)
        silent_times = [t for t, c in out if c.replace(ap.SILENT_FRAME, b"") == b"" and t > 1.1]
        self.assertTrue(silent_times)
        self.assertAlmostEqual(silent_times[0], 1.024 + ap.FILL_AFTER, delta=0.05)
        # the first write covers the wait: three whole frames for ~0.45 s
        first = [c for t, c in out if t == silent_times[0]][0]
        self.assertEqual(first, ap.SILENT_FRAME * 3)
        # so the frames written add up to the time that passed (within a frame)
        total = sum(len(c) // len(ap.SILENT_FRAME) for t, c in out if t > 1.1)
        self.assertAlmostEqual(total * ap.FRAME, 4.0 - 1.024, delta=2 * ap.FRAME)
        gaps = [b - a for a, b in zip(silent_times, silent_times[1:])]
        self.assertTrue(all(0.10 <= g <= 0.16 for g in gaps), gaps)
        self.assertTrue(all(c == ap.SILENT_FRAME for t, c in out if t > silent_times[0]))
        self.assertEqual(p.fills, 1)
        self.assertTrue(p.filling)

    def test_never_more_than_a_quarter_second_without_output_once_filling(self):
        p, out = self.run_pump({}, 30.0)
        times = [t for t, _ in out]
        self.assertLess(max(b - a for a, b in zip(times, times[1:])), 0.25)

    def test_a_long_pause_is_not_caught_up_with_a_burst(self):
        p = ap.Pump(0.0)
        self.assertEqual(p.step(0.0), ap.SILENT_FRAME)
        # the process was frozen for 10 s
        burst = [p.step(10.0 + i * ap.TICK) for i in range(10)]
        self.assertLessEqual(sum(1 for b in burst if b), 3)

    def test_no_silence_without_a_live_picture(self):
        """A camera that is down must not serve a stream of pure silence."""
        p = ap.Pump(0.0)
        out = [p.step(i * ap.TICK, b"", video_alive=False) for i in range(500)]   # 10 s
        self.assertEqual(b"".join(out), b"")
        self.assertEqual(p.silent_frames, 0)
        # the picture comes up: silence starts within one tick
        self.assertEqual(p.step(10.0, b"", video_alive=True), ap.SILENT_FRAME)
        # and real audio still passes with the picture down (video-only stalls happen)
        real = frame(b"R" * 761)
        self.assertEqual(p.step(10.02, real, video_alive=False), real)

    def test_silence_stops_when_the_picture_dies(self):
        p = ap.Pump(0.0)
        a = [p.step(i * ap.TICK, b"", True) for i in range(100)]
        b = [p.step(2.0 + i * ap.TICK, b"", False) for i in range(100)]
        self.assertGreater(sum(1 for x in a if x), 10)
        self.assertEqual(sum(1 for x in b if x), 0)

    def test_status_fields(self):
        p, _ = self.run_pump({1.0: frame(b"R" * 100)}, 1.2)
        st = p.status(1000.0, 1.2)
        self.assertEqual(st["real_frames"], 1)
        self.assertFalse(st["filling"])
        self.assertAlmostEqual(st["last_real_age"], 0.2, delta=0.03)
        p2, _ = self.run_pump({}, 3.0)
        st2 = p2.status(1000.0, 3.0)
        self.assertTrue(st2["filling"])
        self.assertIsNone(st2["last_real_age"])
        self.assertAlmostEqual(st2["filling_for"], 3.0, delta=0.05)


class PumpProcessTests(unittest.TestCase):
    """The real process against a real FIFO."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fifo = os.path.join(self.tmp, "owlet-audio-cam")
        self.env = dict(os.environ, TMPDIR=self.tmp, OWLET_VITALS_DIR=self.tmp)
        self.env.pop("OWLET_AUDIO_FIFO", None)
        self.proc = None

    def tearDown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        if self.proc:
            self.proc.stdout.close()

    def beat(self):
        with open(os.path.join(self.tmp, "owlet-video-cam"), "a"):
            pass
        os.utime(os.path.join(self.tmp, "owlet-video-cam"))

    def start(self):
        self.beat()
        script = os.path.join(os.path.dirname(__file__), "..", "audio_pump.py")
        self.proc = subprocess.Popen([sys.executable, script, "cam"], stdout=subprocess.PIPE, env=self.env)
        os.set_blocking(self.proc.stdout.fileno(), False)

    def read_for(self, seconds):
        end = time.time() + seconds
        got = b""
        while time.time() < end:
            try:
                got += os.read(self.proc.stdout.fileno(), 65536) or b""
            except BlockingIOError:
                pass
            time.sleep(0.02)
        return ap.AdtsSplitter().feed(got)

    def test_silence_without_a_fifo_then_real_frames_once_a_writer_appears(self):
        self.start()                                   # the FIFO doesn't exist yet
        first = self.read_for(0.7)
        self.assertGreaterEqual(len(first), 3)
        self.assertTrue(all(f == ap.SILENT_FRAME for f in first))

        os.mkfifo(self.fifo)
        deadline = time.time() + 3
        fd = -1
        while fd < 0 and time.time() < deadline:      # tutk_client's non-blocking open
            try:
                fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                time.sleep(0.05)
        self.assertGreaterEqual(fd, 0, "the pump never opened the FIFO's read end")
        real = frame(b"R" * 761)
        for _ in range(6):
            os.write(fd, real)
            time.sleep(0.05)
        got = self.read_for(0.4)
        self.assertEqual([f for f in got if f != ap.SILENT_FRAME], [real] * 6)

        os.close(fd)                                   # the writer goes away
        self.beat()
        later = self.read_for(1.2)
        self.assertIn(ap.SILENT_FRAME, later)
        self.assertIsNone(self.proc.poll(), "the pump outlives its writer")

        fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)   # and takes a new one
        os.write(fd, real)
        self.assertIn(real, self.read_for(0.4))
        os.close(fd)

    def test_silent_until_the_picture_is_live(self):
        os.unlink(os.path.join(self.tmp, "owlet-video-cam")) if os.path.exists(
            os.path.join(self.tmp, "owlet-video-cam")) else None
        script = os.path.join(os.path.dirname(__file__), "..", "audio_pump.py")
        self.proc = subprocess.Popen([sys.executable, script, "cam"], stdout=subprocess.PIPE, env=self.env)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.assertEqual(self.read_for(0.8), [])
        self.beat()
        got = self.read_for(1.2)
        self.assertTrue(got and all(f == ap.SILENT_FRAME for f in got))

    def test_exits_when_its_reader_goes_away(self):
        self.start()
        time.sleep(0.3)
        self.proc.stdout.close()
        self.assertEqual(self.proc.wait(timeout=3), 0)
        self.proc.stdout = open(os.devnull, "rb")

    def test_writes_a_status_file(self):
        saved = ap.STATUS_EVERY
        self.start()
        time.sleep(0.6)
        path = os.path.join(self.tmp, "audio-cam.json")
        self.assertTrue(os.path.exists(path))
        import json
        with open(path) as f:
            st = json.load(f)
        self.assertTrue(st["filling"])
        self.assertEqual(st["real_frames"], 0)
        self.assertEqual(saved, ap.STATUS_EVERY)


if __name__ == "__main__":
    unittest.main()
