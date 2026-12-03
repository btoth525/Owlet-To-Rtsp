#!/usr/bin/env python3
"""
audio_pump.py — the camera's audio as a stream that NEVER stops.

    audio_pump.py <camera>      ADTS AAC on stdout, forever

Sits between the audio FIFO (tutk_client writes the camera's ADTS AAC frames into
it) and the audio producer's ffmpeg (see config_store._audio_source). It passes
every real frame through untouched, and whenever no frame has arrived for
FILL_AFTER seconds it writes a silent AAC frame every FRAME seconds until the
camera's sound is back.

Why this exists (2026-12-02): the audio producer used to read the FIFO directly,
so it produced nothing whenever the camera's audio wasn't flowing: before the
first frame of a session, while talk-back holds the mic (half-duplex), when the
audio thread stalls, while the P2P session reconnects. A stream that ADVERTISES an
audio track and then delivers none is poison for recorders: Frigate's record
ffmpeg (`-c:a aac`) waits for a first audio packet and writes nothing at all —
26 minutes of the nursery camera went unrecorded that way, with no error anywhere.
With the pump the audio track carries sound or silence from the moment go2rtc
launches the producer, whatever tutk_client is doing.

Silence is only ever added to a LIVE picture. tutk_client touches a heartbeat
file (${TMPDIR}/owlet-video-<camera>) about once a second while video frames
flow; when that goes stale (camera unreachable, session reconnecting) the pump
writes nothing, exactly like the old reader. Otherwise a camera that is down
would still serve a "working" stream of pure silence — and a dark, silent
nursery is precisely what a healthy monitor looks like at night.

Design rules:
  * It never blocks on the FIFO. The read end is opened O_NONBLOCK, so there is no
    open() that waits for a writer, and a missing FIFO just means "silence for
    now" (it is re-checked every tick). That also keeps tutk_client's
    non-blocking O_WRONLY open succeeding: a reader is always present.
  * Whole ADTS frames only, real or silent, so the decoder never loses sync. A
    partial frame from the FIFO is held until its rest arrives.
  * The silent frame is a real AAC-LC 8 kHz mono frame with the same ADTS header
    the camera sends (fff16c40…), so the two splice without a format change.
  * stdout going away (ffmpeg exited) ends the pump; go2rtc relaunches the pair.

It also keeps a small status file (<config>/vitals/audio-<camera>.json) that the
health report reads: how many real and silent frames, when the camera's sound
last arrived, and whether silence is being filled in right now.
"""
from __future__ import annotations

import errno
import json
import os
import signal
import sys
import time

# One AAC frame = 1024 samples at 8 kHz.
FRAME = 1024 / 8000.0
# The camera's frames arrive in bursts (measured: up to ~215 ms between writes with
# everything healthy). Silence only starts well past that, so a normal burst gap is
# never patched with a silent frame.
FILL_AFTER = float(os.environ.get("OWLET_AUDIO_FILL_AFTER") or "0.45")
TICK = 0.02
STATUS_EVERY = 5.0
# The picture counts as live while a video frame was forwarded this recently
# (tutk_client beats once a second; it declares a session dead after 15 s).
VIDEO_FRESH = float(os.environ.get("OWLET_AUDIO_VIDEO_FRESH") or "5")

# AAC-LC, 8 kHz, mono, one frame of digital silence (ADTS, no CRC). Made with
#   ffmpeg -f lavfi -i anullsrc=r=8000:cl=mono -c:a aac -f adts
# and identical for every frame after the encoder's first.
SILENT_FRAME = bytes.fromhex("fff16c40017ffc01182007")

MAX_FRAME = 8191          # 13-bit ADTS frame length
MAX_BUFFER = 256 * 1024   # never hold more than this waiting for a frame's rest


def adts_frame_length(header: bytes) -> int:
    """Frame length from a 7-byte ADTS header, or 0 if this isn't one."""
    if len(header) < 7 or header[0] != 0xFF or (header[1] & 0xF6) != 0xF0:
        return 0
    n = ((header[3] & 0x03) << 11) | (header[4] << 3) | (header[5] >> 5)
    return n if 7 <= n <= MAX_FRAME else 0


class AdtsSplitter:
    """Cuts a byte stream into whole ADTS frames, resynchronising on garbage."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.dropped = 0   # bytes thrown away while hunting for a sync word

    def feed(self, data: bytes) -> list[bytes]:
        self.buf += data
        out: list[bytes] = []
        while True:
            if len(self.buf) < 7:
                break
            n = adts_frame_length(self.buf[:7])
            if not n:
                # Not at a frame start: skip to the next possible sync byte.
                nxt = self.buf.find(b"\xff", 1)
                cut = nxt if nxt > 0 else len(self.buf)
                self.dropped += cut
                del self.buf[:cut]
                continue
            if len(self.buf) < n:
                break
            out.append(bytes(self.buf[:n]))
            del self.buf[:n]
        if len(self.buf) > MAX_BUFFER:   # a stuck partial frame can't grow forever
            self.dropped += len(self.buf)
            self.buf.clear()
        return out


class Pump:
    """The decision logic, free of I/O so it can be tested with a fake clock.

    step(now, data) returns the bytes to write for this tick: real frames found in
    `data`, or one silent frame if it is time for one, or nothing."""

    def __init__(self, now: float) -> None:
        self.splitter = AdtsSplitter()
        self.started = now
        self.last_real = None        # when the last real frame was passed through
        self.last_out = None         # when anything was last written
        self.next_silent = now       # silence starts at once: nothing has arrived yet
        self.filling = True
        self.filling_since = now
        self.real_frames = 0
        self.silent_frames = 0
        self.fills = 0               # how many separate silences were filled
        self.video_alive = False

    def step(self, now: float, data: bytes = b"", video_alive: bool = True) -> bytes:
        self.video_alive = video_alive
        frames = self.splitter.feed(data) if data else []
        if frames:
            self.real_frames += len(frames)
            self.last_real = self.last_out = now
            if self.filling:
                self.filling = False
                self.filling_since = None
            return b"".join(frames)
        if not self.filling:
            if now - (self.last_real or self.started) < FILL_AFTER:
                return b""
            self.filling = True
            self.filling_since = now
            self.fills += 1
            if video_alive:
                # Cover the wait we just sat through, so the sound's timeline
                # stays in step with the picture's: whole frames, at once.
                n = int((now - (self.last_out or now)) / FRAME)
                self.next_silent = now + FRAME
                self.silent_frames += n
                self.last_out = now
                return SILENT_FRAME * n
            self.next_silent = now
        if not video_alive:
            # No picture: add nothing. When it returns, silence resumes at once.
            self.next_silent = now
            return b""
        if now < self.next_silent:
            return b""
        # Keep to the frame clock, but never "catch up" a long pause (a frozen
        # process) with a burst of silence.
        self.next_silent = max(self.next_silent + FRAME, now)
        self.silent_frames += 1
        self.last_out = now
        return SILENT_FRAME

    def status(self, wall: float, now: float) -> dict:
        age = None if self.last_real is None else round(now - self.last_real, 2)
        return {
            "updated": round(wall, 2),
            "pid": os.getpid(),
            "uptime": round(now - self.started, 1),
            "real_frames": self.real_frames,
            "silent_frames": self.silent_frames,
            "fills": self.fills,
            "video_alive": self.video_alive,
            "filling": self.filling,
            "filling_for": round(now - self.filling_since, 1) if self.filling else 0,
            "last_real_age": age,
            "resync_bytes": self.splitter.dropped,
        }


def status_path(name: str) -> str:
    base = os.environ.get("OWLET_VITALS_DIR") or "/config/vitals"
    return os.path.join(base, f"audio-{name}.json")


def _write_status(path: str, data: dict) -> None:
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _open_fifo(path: str) -> int:
    """The FIFO's read end, non-blocking, or -1 if it isn't there (yet)."""
    try:
        return os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return -1


def _quiet_stdout() -> None:
    """Our reader is gone: point stdout at /dev/null so the interpreter's exit
    flush can't fail (and turn a clean stop into exit status 120)."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except OSError:
        pass


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: audio_pump.py <camera>\n")
        return 2
    name = sys.argv[1]
    tmp = os.environ.get("TMPDIR") or "/tmp"
    fifo_path = os.environ.get("OWLET_AUDIO_FIFO") or os.path.join(tmp, f"owlet-audio-{name}")
    spath = status_path(name)
    beat_path = os.path.join(tmp, f"owlet-video-{name}")
    video_alive = False
    last_beat_check = 0.0

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # An orphaned pump would be a second reader on the FIFO (see procguard.py).
    try:
        import procguard
        procguard.exit_when_orphaned()
        # One reader on the FIFO, ever: a pump left over from an earlier launch
        # of this source goes first.
        procguard.take_over("audio", name, "audio_pump.py", wait=3.0)
    except Exception:  # noqa: BLE001
        pass
    out = sys.stdout.buffer
    pump = Pump(time.monotonic())
    fd = -1
    fifo_ino = None
    last_status = 0.0
    try:
        while True:
            now = time.monotonic()
            data = b""
            if fd < 0:
                fd = _open_fifo(fifo_path)
                if fd >= 0:
                    fifo_ino = os.fstat(fd).st_ino
            if fd >= 0:
                try:
                    data = os.read(fd, 65536)
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                        os.close(fd)
                        fd = -1
            if now - last_beat_check >= 0.5:
                last_beat_check = now
                try:
                    video_alive = time.time() - os.stat(beat_path).st_mtime < VIDEO_FRESH
                except OSError:
                    video_alive = False
            chunk = pump.step(now, data, video_alive)
            if chunk:
                out.write(chunk)
                out.flush()
            if now - last_status >= STATUS_EVERY:
                last_status = now
                _write_status(spath, pump.status(time.time(), now))
                # If someone replaced the FIFO (rm + mkfifo), follow the new one
                # rather than listening to an unlinked pipe forever.
                if fd >= 0:
                    try:
                        if os.stat(fifo_path).st_ino != fifo_ino:
                            os.close(fd)
                            fd = -1
                    except OSError:
                        pass
            if not data:
                time.sleep(TICK)
    except (BrokenPipeError, KeyboardInterrupt, SystemExit):
        _quiet_stdout()
        return 0
    except OSError as e:
        if e.errno == errno.EPIPE:
            _quiet_stdout()
            return 0
        raise
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
