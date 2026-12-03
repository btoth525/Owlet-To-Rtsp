#!/usr/bin/env python3
"""
procguard.py — a stream process must not outlive the wrapper go2rtc started it in.

Every source in the generated go2rtc config is `bash -c '<python> | ffmpeg …'`.
When go2rtc stops or times out a source it kills the BASH (os/exec kills the
direct child only); the python and the ffmpeg live on as orphans until something
makes them write into a closed pipe. For tutk_client that "something" may never
come: a session with no video writes nothing, so the orphan keeps reconnecting
and holding the camera's single P2P slot while go2rtc's next launch fights it for
the camera (the "duplicate tutk_client, -13/-14" churn, and the ffmpegs found
parked for days in open()). An orphaned audio pump is a second reader on the
audio FIFO.

exit_when_orphaned() watches the parent PID from a small daemon thread. The
moment the wrapper is gone it sends this process SIGTERM — the same clean path a
container stop uses, so tutk_client's handler unwinds through stream_once()'s
`finally` and releases the camera session — and hard-exits a few seconds later
if that somehow didn't finish.

A process whose parent was already init when it started (run by hand, or
without a wrapper) is left alone.
"""
from __future__ import annotations

import os
import signal
import threading
import time


def exit_when_orphaned(log=None, interval: float = 1.0, grace: float = 10.0) -> bool:
    """Start the guard. Returns False (and does nothing) if there is no wrapper."""
    parent = os.getppid()
    if parent <= 1:
        return False

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(interval)
        if log:
            try:
                log("wrapper process is gone (go2rtc stopped this source) — exiting cleanly")
            except Exception:  # noqa: BLE001
                pass
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            pass
        time.sleep(grace)
        os._exit(0)

    threading.Thread(target=watch, name="orphan-guard", daemon=True).start()
    return True


# --------------------------------------------------------------------------- #
# one pipeline per camera: the newest launch wins
# --------------------------------------------------------------------------- #
# go2rtc gives up on a source's RTSP connection after 15 s without a packet and
# launches the source again — WITHOUT stopping the first launch (its bash is
# still alive, so the orphan guard above never fires; seen on 1.9.15 with the
# simulated camera, 2026-12-02: picture stalls, sound keeps flowing, and 15 s
# later there are two camera clients). For the Owlet that is poison: the camera
# has ONE P2P session, so the stale client and the new one take it from each
# other in turns. go2rtc only relaunches a source it has abandoned, so the rule
# is simple: a starting process first stops its predecessor and waits for it to
# be gone (tutk_client releases the camera session on SIGTERM).

def _pid_path(role: str, camera: str) -> str:
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, f"owlet-pid-{role}-{camera}")


def _is_running(pid: int, script: str) -> bool:
    """Is `pid` alive AND running `script` (so a recycled PID is never signalled)?"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read().split(b"\0")
    except OSError:
        return False
    return any(os.path.basename(a) == script.encode() for a in argv[:3])


def take_over(role: str, camera: str, script: str, log=None,
              wait: float = 8.0, pid_path: str | None = None) -> int:
    """Stop the previous `script` process recorded for (role, camera), wait for
    it to exit, then record this process. Returns the PID it stopped, or 0."""
    path = pid_path or _pid_path(role, camera)
    stopped = 0
    try:
        with open(path) as f:
            old = int(f.read().strip() or 0)
    except (OSError, ValueError):
        old = 0
    if old > 1 and old != os.getpid() and _is_running(old, script):
        stopped = old
        if log:
            log(f"an older {script} (pid {old}) is still running for this camera — "
                "stopping it first (one pipeline per camera, the newest wins)")
        try:
            os.kill(old, signal.SIGTERM)
        except OSError:
            pass
        end = time.time() + wait
        while time.time() < end and _is_running(old, script):
            time.sleep(0.1)
        if _is_running(old, script):
            if log:
                log(f"pid {old} ignored SIGTERM for {wait:.0f}s -> SIGKILL")
            try:
                os.kill(old, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.2)
    try:
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w") as f:
            f.write(f"{os.getpid()}\n")
        os.replace(tmp, path)
    except OSError:
        pass
    return stopped
