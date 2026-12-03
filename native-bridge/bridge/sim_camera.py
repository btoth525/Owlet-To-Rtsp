#!/usr/bin/env python3
"""
sim_camera.py — a stand-in for tutk_client.py that needs no camera.

The Owlet cam accepts ONE P2P session, so a second copy of the bridge can never
be tested against the real thing while the first is serving the nursery. This
plays tutk_client's part with generated media instead, through the very same
plumbing: H.264 Annex-B on stdout (a moving test pattern with a clock) and ADTS
AAC-LC 8 kHz mono frames written into OWLET_AUDIO_FIFO (a tone), in the camera's
bursty rhythm. Everything downstream — the generated go2rtc config, the audio
pump, the spares, the watchdog, the health report — runs unmodified.

It is used by the image's build-time smoke test (smoke_test.py) and by a test
container on other ports. It only ever runs when the file /config/SIMULATE_CAMERA
exists: tutk_client.py's main() hands over to it then, so the process tree looks
exactly like the real one to the watchdog. A real install never has that file.

Faults can be injected while it runs by writing words into
${TMPDIR:-/tmp}/owlet-sim-<camera>.ctl:

    audio_off     stop writing audio (the camera's mic paused / audio thread stuck)
    video_off     stop writing video (a stalled P2P session)

An empty or missing file means everything flows.
"""
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import threading
import time

from audio_pump import AdtsSplitter

TMP = os.environ.get("TMPDIR") or "/tmp"
AUDIO_FIFO = os.environ.get("OWLET_AUDIO_FIFO", "")
TALK_FIFO = os.environ.get("OWLET_TALK_FIFO", "")
BURST = max(1, int(os.environ.get("OWLET_SIM_BURST") or "1"))   # audio frames per write


def _cam_name() -> str:
    base = os.path.basename(TALK_FIFO)
    return base[len("owlet-talk-"):] if base.startswith("owlet-talk-") else "owlet"


def log(*a) -> None:
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S") + " [sim] " + " ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


def _flags() -> set[str]:
    try:
        with open(os.path.join(TMP, f"owlet-sim-{_cam_name()}.ctl")) as f:
            return set(f.read().split())
    except OSError:
        return set()


def _audio(stop: threading.Event) -> None:
    if not AUDIO_FIFO:
        return
    enc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-re",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000",
         "-af", "volume=0.25", "-ac", "1", "-c:a", "aac", "-b:a", "48k", "-f", "adts", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    split = AdtsSplitter()
    fd = -1
    held: list[bytes] = []
    frames = 0
    try:
        while not stop.is_set():
            data = enc.stdout.read1(4096)
            if not data:
                break
            for frame in split.feed(data):
                if "audio_off" in _flags():
                    held.clear()
                    continue
                held.append(frame)
                if len(held) < BURST:
                    continue
                if fd < 0:
                    # Same dance as tutk_client: non-blocking open (fails until a
                    # reader exists), then blocking so frames are written whole.
                    try:
                        fd = os.open(AUDIO_FIFO, os.O_WRONLY | os.O_NONBLOCK)
                        fl = fcntl.fcntl(fd, fcntl.F_GETFL)
                        fcntl.fcntl(fd, fcntl.F_SETFL, fl & ~os.O_NONBLOCK)
                        log(f"[audio] muxing audio -> {AUDIO_FIFO}")
                    except OSError:
                        fd = -1
                if fd >= 0:
                    try:
                        for f in held:
                            os.write(fd, f)
                        frames += len(held)
                    except OSError:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        fd = -1
                held.clear()
    finally:
        enc.kill()
        if fd >= 0:
            os.close(fd)
        log(f"[audio] stopped after {frames} frames")


def main() -> int:
    log(f"simulated camera '{_cam_name()}' starting (no P2P session is opened)")
    stop = threading.Event()
    threading.Thread(target=_audio, args=(stop,), daemon=True).start()
    video = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-re",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=15",
         "-vf", "drawtext=fontfile=/app/fonts/DejaVuSans.ttf:text='SIMULATED %{localtime}'"
                ":fontcolor=white:fontsize=48:box=1:boxcolor=black@0.6:x=40:y=40",
         "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
         "-pix_fmt", "yuv420p", "-g", "30", "-b:v", "1500k", "-f", "h264", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def _bye(signum=0, *_):
        log(f"signal {signum}: clean exit (the real client releases the camera session here)")
        stop.set()
        video.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGINT, _bye)
    import procguard
    procguard.exit_when_orphaned(log)
    procguard.take_over("video", _cam_name(), "tutk_client.py", log)
    out = sys.stdout.buffer
    sent = 0
    last = time.time()
    beat = 0.0
    beat_path = os.path.join(TMP, "owlet-video-" + _cam_name())
    try:
        while True:
            data = video.stdout.read1(65536)
            if not data:
                log("video generator ended")
                return 1
            if "video_off" in _flags():
                continue          # keep draining the encoder, forward nothing
            out.write(data)
            out.flush()
            sent += len(data)
            if time.time() - beat >= 1.0:          # the video heartbeat, as tutk_client
                beat = time.time()
                try:
                    os.utime(beat_path)
                except OSError:
                    try:
                        open(beat_path, "a").close()
                    except OSError:
                        pass
            if time.time() - last > 15:
                log(f"{sent} video bytes forwarded")
                last = time.time()
    except BrokenPipeError:
        log("stdout closed (downstream ffmpeg gone): clean exit")
        return 0
    finally:
        stop.set()
        video.kill()


if __name__ == "__main__":
    sys.exit(main())
