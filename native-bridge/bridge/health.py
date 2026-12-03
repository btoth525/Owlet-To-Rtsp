#!/usr/bin/env python3
"""
health.py — one plain answer to "is the bridge healthy right now, and if not, why".

    GET /api/health            (webapp.py)   JSON, always 200
    GET /api/health?strict=1                 same JSON, 503 when not ok
    python3 health.py                        print it; exit 0 ok / 1 not ok

Until now the only outside sign of trouble was a recorder's gaps. Each camera's
report is built from what the bridge already knows:

  video    the watchdog's probe of the local RTSP stream (vitals/watchdog.json):
           is it serving frames, and since when not.
  audio    the audio pump's status file (vitals/audio-<camera>.json): is the
           camera's own sound arriving, or is the pump filling in silence, and for
           how long. A long fill with the picture up means you would not hear the
           room — the one thing a baby monitor must never hide.
  readers  how many processes read the camera's audio FIFO. Exactly one is right;
           more than one splits the sound between them (2026-12-02: four readers,
           22 s of silence in every 30).
  spares   how many self-heal stream objects are still unused.

`problems` is a list of plain sentences; `ok` is true when it is empty.
"""
from __future__ import annotations

import json
import os
import sys
import time

import config_store as cs

# The picture may be away this long (a reconnect in flight) before it is a problem.
VIDEO_GRACE = int(os.environ.get("OWLET_HEALTH_VIDEO_GRACE") or "60")
# Talk-back holds the mic (half-duplex), so a short fill is normal.
AUDIO_GRACE = int(os.environ.get("OWLET_HEALTH_AUDIO_GRACE") or "120")
# The pump rewrites its status every 5 s.
PUMP_STALE = 30
SPARES_LOW = 2


def _read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def camera_report(name: str, watchdog: dict | None, pump: dict | None, readers: int,
                  streams: dict | None, now: float) -> dict:
    """Pure: everything it needs is passed in (see report())."""
    problems: list[str] = []
    wd = ((watchdog or {}).get("cameras") or {}).get(name)
    wd_fresh = bool(watchdog) and now - float(watchdog.get("updated") or 0) < 120

    video = {"alive": None, "down_for": 0}
    if wd and wd_fresh:
        video["alive"] = bool(wd.get("alive"))
        if not video["alive"]:
            since = wd.get("stalled_since") or wd.get("last_alive") or now
            video["down_for"] = int(max(0, now - float(since)))
            if video["down_for"] >= VIDEO_GRACE:
                problems.append(f"no picture for {video['down_for']} s")
        video["stream_restarts"] = int(wd.get("producer_restarts") or 0)

    age = cs.video_beat_age(name, now)
    video["last_frame_age"] = None if age is None else round(age, 1)

    audio = {"pump_running": False, "camera_sound": None, "silence_for": 0}
    if pump and now - float(pump.get("updated") or 0) < PUMP_STALE:
        audio["pump_running"] = True
        audio["camera_sound"] = not pump.get("filling")
        audio["silence_for"] = int(pump.get("filling_for") or 0)
        audio["real_frames"] = pump.get("real_frames")
        audio["silent_frames"] = pump.get("silent_frames")
        audio["fills"] = pump.get("fills")
        if pump.get("filling") and audio["silence_for"] >= AUDIO_GRACE and video["alive"]:
            problems.append(f"the picture is up but the camera's sound has been missing for "
                            f"{audio['silence_for']} s (silence is being filled in)")
    elif video["alive"]:
        problems.append("the audio pump is not running: the stream has no sound")

    audio["readers"] = readers
    if readers > 1:
        problems.append(f"{readers} readers on the camera's audio feed (they split the sound); "
                        "there must be one")

    current = cs.current_audio_stream(name)
    spares_left = None
    if streams and cs.SPARE_STREAMS > 0:
        spares_left = sum(1 for sp in cs.spare_names(name)
                          if sp in streams and streams[sp].get("consumers") is None)
        if spares_left <= SPARES_LOW:
            problems.append(f"only {spares_left} spare stream(s) left; restart the container "
                            "at a quiet moment to get all of them back")
    return {
        "ok": not problems,
        "problems": problems,
        "video": video,
        "audio": audio,
        "stream_object": current,
        "spares_left": spares_left,
    }


def report(streams: dict | None = None) -> dict:
    now = time.time()
    names = cs.streamable_names()
    watchdog = _read_json(os.path.join(cs.CONFIG_DIR, "vitals", "watchdog.json"))
    cameras = {}
    for name in names:
        pump = _read_json(os.path.join(cs.CONFIG_DIR, "vitals", f"audio-{cs.slugify(name)}.json"))
        cameras[name] = camera_report(name, watchdog, pump, len(cs.audio_reader_pids(name)),
                                      streams, now)
    problems = [f"{n}: {p}" for n, c in cameras.items() for p in c["problems"]]
    if streams is None:
        problems.append("go2rtc is not answering")
    restarts = (watchdog or {}).get("container_restarts") or {}
    return {
        "ok": not problems,
        "problems": problems,
        "checked": int(now),
        "cameras": cameras,
        "watchdog_running": bool(watchdog) and now - float(watchdog.get("updated") or 0) < 120,
        "last_container_restart": int(restarts.get("last") or 0) or None,
    }


def _streams():
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cs.G_HTTP}/api/streams", timeout=4) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        return None


if __name__ == "__main__":
    rep = report(_streams())
    print(json.dumps(rep, indent=1))
    sys.exit(0 if rep["ok"] else 1)
