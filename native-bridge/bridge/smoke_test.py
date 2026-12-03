#!/usr/bin/env python3
"""
smoke_test.py — boot the whole bridge with a simulated camera and prove a stream
comes out. Run while the image is being BUILT (Dockerfile.bionic), so an image
that can't start never gets published:

    2026-12-02: a start script copied in without its execute bit crash-looped the
    container for five minutes on the nursery camera. Nothing in the build
    noticed, because nothing in the build ever started the thing.

What must hold, or the build fails:
  1. start-bionic.sh starts (execute bit, interpreter path, imports).
  2. go2rtc serves the camera's stream with a picture AND a sound track.
  3. The sound track keeps delivering packets while the camera sends no audio at
     all (the audio pump fills silence) — a recorder connecting in that moment
     gets a file with both tracks.
  4. Exactly one process reads the camera's audio feed.
  5. /api/health answers and reports ok.

Uses only what the image ships. Leaves /config as it found it.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

CONFIG = "/config"
TMP = os.environ.get("TMPDIR") or "/tmp"
RTSP = "rtsp://127.0.0.1:8554/owlet"
CTL = os.path.join(TMP, "owlet-sim-owlet.ctl")


def say(m: str) -> None:
    print(f"[smoke] {m}", flush=True)


def probe() -> list[str]:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries",
         "stream=codec_name", "-of", "csv=p=0", RTSP],
        capture_output=True, text=True, timeout=25)
    return [c.strip().strip(",") for c in r.stdout.split() if c.strip()]


def wait_for(what: str, fn, seconds: float):
    end = time.time() + seconds
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1)
    raise SystemExit(f"[smoke] FAILED: {what} (last: {last!r})")


def http_json(url: str):
    """The panel is HTTPS (self-signed) when the image has openssl, else HTTP."""
    import ssl
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(url.replace("http://", "https://", 1), timeout=5, context=ctx) as r:
            return json.load(r)


def kill_everything_else() -> None:
    """Stop every process but this one and its ancestors, by PID (never by a
    name pattern: a pattern that matches /app/ matches this script too)."""
    keep = set()
    pid = os.getpid()
    while pid > 0 and pid not in keep:
        keep.add(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    for d in os.listdir("/proc"):
        if d.isdigit() and int(d) not in keep and int(d) != 1:
            try:
                os.kill(int(d), signal.SIGKILL)
            except OSError:
                pass


def record(seconds: int, path: str) -> dict:
    """What a recorder does: copy the picture, transcode the sound to AAC."""
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-rtsp_transport", "tcp", "-timeout", "15000000", "-i", RTSP,
             "-t", str(seconds), "-c:v", "copy", "-c:a", "aac", path],
            timeout=seconds + 40, check=False)
    except subprocess.TimeoutExpired:
        # exactly the failure this test exists for: the recorder sat waiting for
        # a sound track that never delivered a packet
        say("the recorder never finished (it was still waiting for a track)")
        return {}
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,nb_frames,duration",
         "-of", "json", path], capture_output=True, text=True, timeout=20)
    out = {}
    for s in (json.loads(r.stdout or "{}").get("streams") or []):
        out[s["codec_type"]] = float(s.get("duration") or 0)
    return out


def main() -> int:
    existed = os.path.isdir(CONFIG) and bool(os.listdir(CONFIG))
    if existed:
        raise SystemExit("[smoke] refusing to run: /config is not empty (this is a build-time test)")
    os.makedirs(CONFIG, exist_ok=True)
    with open(os.path.join(CONFIG, "owlet.yaml"), "w") as f:
        json.dump({"cameras": [{"name": "owlet", "uid": "SIMULATED0000000000A", "authkey": "simulate"}]}, f)
    open(os.path.join(CONFIG, "SIMULATE_CAMERA"), "w").close()
    if os.path.exists(CTL):
        os.unlink(CTL)

    env = dict(os.environ, OWLET_VITALS_POLL="0", OWLET_WATCHDOG_GRACE="5", OWLET_WATCHDOG_INTERVAL="5")
    boot = subprocess.Popen(["/app/start-bionic.sh"], env=env, start_new_session=True)
    try:
        codecs = wait_for("the stream never served a picture and a sound track",
                          lambda: (c := probe()) and "h264" in c and "opus" in c and c, 90)
        say(f"stream is up: {codecs}")

        health = lambda: http_json("http://127.0.0.1:8088/api/health")  # noqa: E731
        wait_for("the camera's sound never reached the pump",
                 lambda: health()["cameras"]["owlet"]["audio"]["camera_sound"] is True, 40)
        say("camera sound is flowing through the pump")

        # 3. the camera goes quiet: the pump must keep the sound track alive
        with open(CTL, "w") as f:
            f.write("audio_off\n")
        st = wait_for("the audio pump never reported filling silence",
                      lambda: (s := http_json("http://127.0.0.1:8088/api/health"))
                      and s["cameras"]["owlet"]["audio"]["camera_sound"] is False and s, 30)
        say("camera audio off: pump reports it is filling silence")
        got = record(8, os.path.join(TMP, "smoke.mp4"))
        if got.get("video", 0) < 5 or got.get("audio", 0) < 5:
            raise SystemExit(f"[smoke] FAILED: a recording made while the camera was silent "
                             f"is missing a track: {got}")
        say(f"recorded while the camera was silent: {got}")

        os.unlink(CTL)
        st = wait_for("the camera's sound never came back through the pump",
                      lambda: (s := http_json("http://127.0.0.1:8088/api/health"))
                      and s["cameras"]["owlet"]["audio"]["camera_sound"] is True and s, 30)
        readers = st["cameras"]["owlet"]["audio"]["readers"]
        if readers != 1:
            raise SystemExit(f"[smoke] FAILED: {readers} readers on the audio feed, want 1")
        st = wait_for("the health report never said ok",
                      lambda: (s := http_json("http://127.0.0.1:8088/api/health")) and s["ok"] and s, 60)
        say("health: ok, one audio reader, camera sound back")
        return 0
    finally:
        try:
            os.killpg(boot.pid, signal.SIGKILL)
        except OSError:
            pass
        kill_everything_else()
        time.sleep(1)
        shutil.rmtree(CONFIG, ignore_errors=True)
        os.makedirs(CONFIG, exist_ok=True)
        for leftover in (CTL, os.path.join(TMP, "smoke.mp4")):
            if os.path.exists(leftover):
                os.unlink(leftover)


if __name__ == "__main__":
    sys.exit(main())
