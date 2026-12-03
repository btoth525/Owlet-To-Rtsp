"""A stream process ends when the bash wrapper go2rtc started it in is killed."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

BRIDGE = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, BRIDGE)
import config_store as cs  # noqa: E402
import procguard  # noqa: E402

CHILD = r'''
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import procguard
out = sys.argv[2]
def bye(*_):
    open(out, "a").write("clean\n")   # tutk_client releases the camera session here
    sys.exit(0)
signal.signal(signal.SIGTERM, bye)
open(out, "a").write("pid %d guard %s\n" % (os.getpid(), procguard.exit_when_orphaned(interval=0.1)))
while True:
    time.sleep(0.05)                    # a session that never writes to its pipe
'''


class OrphanGuardTests(unittest.TestCase):
    def test_child_exits_cleanly_when_its_wrapper_is_killed(self):
        tmp = tempfile.mkdtemp()
        script = os.path.join(tmp, "child.py")
        out = os.path.join(tmp, "out")
        with open(script, "w") as f:
            f.write(CHILD)
        # the same shape as a generated source: bash -c '<python> | <reader>'
        wrapper = subprocess.Popen(
            ["bash", "-c", f'"{sys.executable}" "{script}" "{BRIDGE}" "{out}" | cat >/dev/null'])
        deadline = time.time() + 5
        while time.time() < deadline and not (os.path.exists(out) and "pid" in open(out).read()):
            time.sleep(0.05)
        first = open(out).read().split()
        pid = int(first[1])
        self.assertEqual(first[3], "True")
        wrapper.kill()                       # what go2rtc does: SIGKILL the bash only
        wrapper.wait()
        deadline = time.time() + 5
        alive = True
        while time.time() < deadline and alive:
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except OSError:
                alive = False
        if alive:
            os.kill(pid, signal.SIGKILL)
        self.assertFalse(alive, "the orphan was still running 5 s after its wrapper died")
        self.assertIn("clean", open(out).read(), "it must leave through its SIGTERM handler")

    def test_no_wrapper_no_guard(self):
        real = os.getppid
        os.getppid = lambda: 1
        try:
            self.assertFalse(procguard.exit_when_orphaned())
        finally:
            os.getppid = real


TAKEOVER_CHILD = r'''
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import procguard
out, pidfile = sys.argv[2], sys.argv[3]
def bye(*_):
    open(out, "a").write("released %d\n" % os.getpid())
    sys.exit(0)
signal.signal(signal.SIGTERM, bye)
stopped = procguard.take_over("video", "cam", os.path.basename(sys.argv[0]), pid_path=pidfile)
open(out, "a").write("started %d stopped %d\n" % (os.getpid(), stopped))
while True:
    time.sleep(0.05)
'''


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc (Linux)")
class TakeOverTests(unittest.TestCase):
    """go2rtc can launch a source again while its earlier launch is still alive;
    the camera has one session, so the newest launch stops the older one first."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.script = os.path.join(self.tmp, "client.py")
        with open(self.script, "w") as f:
            f.write(TAKEOVER_CHILD)
        self.out = os.path.join(self.tmp, "out")
        self.pidfile = os.path.join(self.tmp, "pid")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def launch(self):
        p = subprocess.Popen([sys.executable, self.script, BRIDGE, self.out, self.pidfile])
        self.procs.append(p)
        return p

    def lines(self):
        try:
            return open(self.out).read().splitlines()
        except OSError:
            return []

    def wait_lines(self, n):
        end = time.time() + 6
        while time.time() < end and len(self.lines()) < n:
            time.sleep(0.05)
        return self.lines()

    def test_newest_wins_and_the_old_one_releases_first(self):
        a = self.launch()
        self.assertEqual(self.wait_lines(1), [f"started {a.pid} stopped 0"])
        b = self.launch()
        got = self.wait_lines(3)
        # order matters: the old client let go BEFORE the new one carried on
        self.assertEqual(got[1], f"released {a.pid}")
        self.assertEqual(got[2], f"started {b.pid} stopped {a.pid}")
        self.assertEqual(a.wait(timeout=3), 0)
        self.assertIsNone(b.poll())
        self.assertEqual(open(self.pidfile).read().strip(), str(b.pid))

    def test_a_stale_pid_file_is_ignored(self):
        with open(self.pidfile, "w") as f:
            f.write(f"{os.getpid()}\n")          # alive, but not a client.py
        a = self.launch()
        self.assertEqual(self.wait_lines(1), [f"started {a.pid} stopped 0"])
        with open(self.pidfile, "w") as f:
            f.write("999999\n")                   # not alive
        b = self.launch()
        got = self.wait_lines(2)
        self.assertEqual(got[1], f"started {b.pid} stopped 0")


class ExecOptionTests(unittest.TestCase):
    def test_sources_end_with_the_start_timeout_and_have_no_other_hash(self):
        """go2rtc cuts a source at its FIRST `#`: one inside the command would
        chop the command off there."""
        text = cs.render_go2rtc([{"name": "owlet"}])
        lines = [l.strip()[2:] for l in text.splitlines() if l.strip().startswith("- exec:")]
        cam = [l for l in lines if "tutk_client.py" in l or "audio_pump.py" in l]
        self.assertEqual(len(cam), 2 * (1 + cs.SPARE_STREAMS))
        self.assertEqual(len(cam), 2)        # one picture source, one sound source
        for src in cam:
            self.assertTrue(src.endswith("{output}'#starttimeout=90"), src[-60:])
            self.assertEqual(src.count("#"), 1)
            self.assertNotIn(" #", src)      # " #" would start a YAML comment

    def test_generated_config_is_still_plain_yaml_strings(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        data = yaml.safe_load(cs.render_go2rtc([{"name": "owlet"}]))
        for name, srcs in data["streams"].items():
            for s in srcs:
                self.assertIsInstance(s, str, name)
                if "tutk_client.py" in s:
                    self.assertTrue(s.endswith("#starttimeout=90"))


if __name__ == "__main__":
    unittest.main()
