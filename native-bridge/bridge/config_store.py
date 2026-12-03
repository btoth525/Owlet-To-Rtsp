#!/usr/bin/env python3
"""
config_store.py — the bridge's settings model + go2rtc stream generation.

Single source of truth, shared by webapp.py (the UI), render_streams.py (boot)
and keepalive.py. It stores **account-level** credentials plus a list of
**cameras**, and from that renders:

  * one env file per camera        -> /config/cameras/<name>.env
  * a generated go2rtc config       -> /config/go2rtc.gen.yaml
    (one `exec:` stream per camera, named by the camera's slug)

Backwards compatible: the old single-camera flat config (region/email/…/uid at
the top level) is migrated into a one-element `cameras` list named `owlet`, so an
existing Frigate URL `rtsp://host:8554/owlet` keeps working untouched.

Stdlib only — the go2rtc YAML is hand-rendered so we don't need PyYAML.
"""

from __future__ import annotations

import json
import os
import re

# A WebRTC candidate is "<host-or-ip>:<port>" (v4, bracketed v6, or hostname).
_CAND_RE = re.compile(r"^[\w.\[\]:-]+:\d{1,5}$")


def _atomic_write(path: str, text: str) -> None:
    """Write text to path atomically: tmp file + fsync + os.replace. A crash,
    SIGKILL, or full disk mid-write can never leave a half-written/empty file
    (which previously could silently wipe the saved config)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _sh_squote(v) -> str:
    """Single-quote a value for a sourced shell env file so credential/UI values
    containing $(...), backticks, ;, newlines, etc. can never execute when the
    go2rtc exec sources it with `. <file>`."""
    s = str(v).replace("\n", " ").replace("\r", " ")
    return "'" + s.replace("'", "'\\''") + "'"

# The TUTK license key baked into the Owlet Android app (recovered by decompiling
# it). Pre-filled so a camera connects out of the box.
APP_LICENSE_KEY = (
    "AQAAAGHr2tF3sL8TGR+XirMqZSd8hKY3eBRqKIceLcUSy2okTWYU27qQmwzBORp3tw1yoqiX7l+"
    "yoikFTI+Dzh9M+utHJ/3UBjL8FkYk4kuTSdcE6FtpD3Gidjxnmu2z9TONdpEx15uXvTATqSexOC"
    "GDcldb3xtVXRmH0GoVx9SPKwVPaj7/iYJnPaaURxPzEbEr2Yfd0ckSZoZ8jRH5jxmcJdob"
)

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config/owlet.yaml")
ENV_PATH = os.environ.get("ENV_PATH", "/config/owlet.env")          # legacy primary env (fallback path)
GEN_PATH = os.environ.get("GO2RTC_GEN", "/config/go2rtc.gen.yaml")  # generated go2rtc config
CONFIG_DIR = os.path.dirname(CONFIG_PATH) or "/config"
CAM_DIR = os.path.join(CONFIG_DIR, "cameras")

# go2rtc listen ports INSIDE the container (host mapping is separate).
G_HTTP = int(os.environ.get("GO2RTC_HTTP_PORT", "1984"))
G_RTSP = int(os.environ.get("GO2RTC_RTSP_PORT", "8554"))
G_WEBRTC = int(os.environ.get("GO2RTC_WEBRTC_PORT", "8555"))

DEFAULT_CAM_NAME = "owlet"

# Account-level settings (shared by every camera).
ACCOUNT_FIELDS = ["region", "email", "password", "av_account",
                  "iotype_start", "av_channel", "license_key", "region_code",
                  "webrtc_candidate", "ui_user", "ui_pass"]
ACCOUNT_DEFAULTS: dict[str, str] = {
    "region": "world", "email": "", "password": "",
    "av_account": "admin", "iotype_start": "511", "av_channel": "0",
    "license_key": APP_LICENSE_KEY, "region_code": "3",
    "webrtc_candidate": "", "ui_user": "", "ui_pass": "",
}

# Per-camera settings.
CAMERA_FIELDS = ["name", "camera_dsn", "uid", "authkey", "av_password",
                 "av_security_mode", "skip_speakerstart", "spk_vol"]
CAMERA_DEFAULTS: dict[str, str] = {k: "" for k in CAMERA_FIELDS}

# Home Assistant / MQTT — settable in the UI (env vars still work as defaults).
MQTT_FIELDS = ["enabled", "host", "port", "user", "password", "prefix"]
MQTT_DEFAULTS: dict[str, str] = {
    "enabled": "", "host": "", "port": "1883", "user": "", "password": "",
    "prefix": "homeassistant",
}

# The proven ffmpeg repackage pipeline (kept identical to the single-cam build):
# no `-fflags nobuffer` (it served codec-less RTSP); analyzeduration/probesize so
# it locks onto the first keyframe; wallclock timestamps so bursty P2P frames
# don't drift/stutter.
FFMPEG = ("ffmpeg -hide_banner -loglevel warning -fflags +genpts "
          "-use_wallclock_as_timestamps 1 -analyzeduration 5000000 "
          "-probesize 5000000 -f h264 -i - -c copy -f rtsp -rtsp_transport tcp {output}")


# --------------------------------------------------------------------------- #
# names
# --------------------------------------------------------------------------- #
def slugify(name: str, fallback: str = DEFAULT_CAM_NAME) -> str:
    """A go2rtc-/URL-safe stream name from a human nickname."""
    s = re.sub(r"[^a-z0-9_-]+", "", (name or "").strip().lower().replace(" ", "_"))
    s = s.strip("-_")
    return s or fallback


def _unique(name: str, used: set[str]) -> str:
    if name not in used:
        return name
    i = 2
    while f"{name}-{i}" in used:
        i += 1
    return f"{name}-{i}"


# --------------------------------------------------------------------------- #
# load / migrate
# --------------------------------------------------------------------------- #
def _empty() -> dict:
    cfg = dict(ACCOUNT_DEFAULTS)
    cfg["cameras"] = []
    cfg["mqtt"] = dict(MQTT_DEFAULTS)
    return cfg


def _migrate_flat(data: dict) -> list[dict]:
    """Old config stored a single camera's fields at the top level — fold them
    into a one-element cameras list named 'owlet' (keeps existing URLs working)."""
    cam = {k: (data.get(k) or "") for k in CAMERA_FIELDS}
    cam["name"] = slugify(data.get("camera_name") or DEFAULT_CAM_NAME)
    has = any(cam.get(k) for k in ("camera_dsn", "uid", "authkey"))
    return [cam] if has else []


def _normalize_cameras(cams) -> list[dict]:
    out: list[dict] = []
    used: set[str] = set()
    for c in cams or []:
        if not isinstance(c, dict):
            continue
        cam = {k: (c.get(k) or "") for k in CAMERA_FIELDS}
        cam["name"] = _unique(slugify(cam.get("name")), used)
        used.add(cam["name"])
        out.append(cam)
    return out


def load_config() -> dict:
    """Return {account fields…, 'cameras': [ {camera fields…}, … ]}."""
    cfg = _empty()
    if not os.path.exists(CONFIG_PATH):
        return cfg
    try:
        raw = open(CONFIG_PATH).read()
    except Exception:  # noqa: BLE001
        return cfg
    data: dict = {}
    if raw.lstrip().startswith("{"):
        try:
            data = json.loads(raw) or {}
        except Exception:  # noqa: BLE001
            # Corrupt JSON: DON'T silently fall through to an empty config (the
            # next save would persist that, wiping every camera). Preserve the
            # original so it can be recovered by hand, then return defaults.
            try:
                os.replace(CONFIG_PATH, CONFIG_PATH + ".bad")
            except OSError:
                pass
            return cfg
    else:
        # tolerate an old "key: value" (yaml-ish) flat config
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, _, v = line.partition(":")
            data[k.strip()] = v.strip().strip("\"'")

    for k in ACCOUNT_FIELDS:
        v = data.get(k)
        # don't let an empty saved value clobber a baked-in default
        if (v is None or v == "") and ACCOUNT_DEFAULTS.get(k):
            continue
        if v is not None:
            cfg[k] = v

    cams = data.get("cameras")
    cfg["cameras"] = _normalize_cameras(cams) if isinstance(cams, list) and cams \
        else _migrate_flat(data)

    mq = data.get("mqtt") if isinstance(data.get("mqtt"), dict) else {}

    def _mqv(k: str):
        v = mq.get(k)
        # port/prefix have meaningful defaults — don't let a blank override them
        if (v is None or v == "") and k in ("port", "prefix"):
            return MQTT_DEFAULTS[k]
        return v if v is not None else MQTT_DEFAULTS[k]
    cfg["mqtt"] = {k: _mqv(k) for k in MQTT_FIELDS}
    return cfg


def mqtt_settings(cfg: dict | None = None) -> dict:
    """Effective MQTT config: UI settings, falling back to env vars. `enabled`
    is true if explicitly enabled in the UI or an OWLET_MQTT_HOST env is set."""
    cfg = cfg or load_config()
    m = dict(MQTT_DEFAULTS)
    m.update(cfg.get("mqtt") or {})
    env = os.environ
    host = m.get("host") or env.get("OWLET_MQTT_HOST", "")
    out = {
        "host": host,
        "port": str(m.get("port") or env.get("OWLET_MQTT_PORT") or "1883"),
        "user": m.get("user") or env.get("OWLET_MQTT_USER", ""),
        "password": m.get("password") or env.get("OWLET_MQTT_PASS", ""),
        "prefix": m.get("prefix") or env.get("OWLET_MQTT_PREFIX") or "homeassistant",
    }
    ui_enabled = str(m.get("enabled")).lower() in ("1", "true", "on", "yes")
    out["enabled"] = bool(host) and (ui_enabled or bool(env.get("OWLET_MQTT_HOST")))
    return out


def find_camera(cfg: dict, name: str) -> dict | None:
    for c in cfg.get("cameras") or []:
        if c.get("name") == name:
            return c
    return None


# --------------------------------------------------------------------------- #
# save + generate
# --------------------------------------------------------------------------- #
def _account_of(cfg: dict) -> dict:
    return {k: cfg.get(k, ACCOUNT_DEFAULTS[k]) for k in ACCOUNT_FIELDS}


def save_config(cfg: dict, regenerate: bool = True) -> bool:
    """Persist config (JSON) and regenerate the per-camera envs + go2rtc config.
    Returns False if the config folder isn't writable."""
    account = _account_of(cfg)
    cameras = _normalize_cameras(cfg.get("cameras"))
    out = dict(account)
    out["cameras"] = cameras
    mq = cfg.get("mqtt")
    if isinstance(mq, dict):
        out["mqtt"] = {k: mq.get(k, MQTT_DEFAULTS[k]) for k in MQTT_FIELDS}
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        _atomic_write(CONFIG_PATH, json.dumps(out, indent=2))
    except OSError:
        return False
    if regenerate:
        try:
            generate(account, cameras)
        except OSError:
            return False
    return True


def camera_env(account: dict, cam: dict) -> dict[str, str]:
    """The OWLET_* env tutk_client.py reads for one camera."""
    env = {
        "OWLET_REGION": account.get("region", "world"),
        "OWLET_EMAIL": account.get("email", ""),
        "OWLET_PASSWORD": account.get("password", ""),
        "OWLET_AV_ACCOUNT": account.get("av_account", "admin"),
        "OWLET_IOTYPE_START": account.get("iotype_start", "511"),
        "OWLET_AV_CHANNEL": account.get("av_channel", "0"),
        "OWLET_LICENSE_KEY": account.get("license_key", APP_LICENSE_KEY),
        "OWLET_REGION_CODE": account.get("region_code", "3"),
        "OWLET_CAMERA_DSN": cam.get("camera_dsn", ""),
        "OWLET_UID": cam.get("uid", ""),
        "OWLET_AUTHKEY": cam.get("authkey", ""),
        "OWLET_AV_PASSWORD": cam.get("av_password", ""),
        "OWLET_CAMERA_NAME": cam.get("name", ""),
    }
    if cam.get("av_security_mode"):
        env["OWLET_AV_SECURITY_MODE"] = cam["av_security_mode"]
    if cam.get("skip_speakerstart"):
        env["OWLET_SKIP_SPEAKERSTART"] = "1"
    if str(cam.get("spk_vol", "")).strip() != "":
        env["OWLET_SPK_VOL"] = str(cam["spk_vol"]).strip()
    return env


def _write_env(path: str, env: dict[str, str]) -> None:
    lines = ["# generated by owlet-bridge — do not edit (rewritten on save)"]
    for k, v in env.items():
        lines.append(f"{k}={_sh_squote(v)}")
    _atomic_write(path, "\n".join(lines) + "\n")


def _exec_source(name: str) -> str:
    """go2rtc `exec:` source for one camera: source its env, set up the talk +
    audio FIFOs, run tutk_client (H.264 -> stdout) piped to ffmpeg, repackaged
    to RTSP.

    THE VIDEO PIPELINE IS UNCHANGED from the proven :latest build: still one
    ffmpeg with a single H.264 stdin input and `-c:v copy`. Camera audio is NOT
    muxed here. It used to be attempted as a second `-i <fifo>` on this ffmpeg,
    which is what the old "VIDEO-ONLY, audio intentionally omitted" note was
    about, and there are two independent reasons never to go back to that:

      * a named-pipe input blocks ffmpeg until a writer appears, delaying (or
        preventing) the RTSP publish, so consumers get "Invalid data found
        when processing input" — i.e. no picture; and
      * `_audio_probe` STOPS writing while talk-back is active (half-duplex is
        mandatory: simultaneous TUTK send+recv wedges the camera's single AV
        session). A starved audio input in the same mux makes ffmpeg hold video
        back on DTS interleave, so every press of "Talk" would hitch the
        picture.

    Instead the audio rides its own producer (`_audio_source`) which go2rtc
    merges into the same stream. If audio never starts, starves, or dies, the
    video producer neither knows nor cares — go2rtc just serves video.

    This function's only audio-related job is to hand tutk_client the FIFO to
    write into (OWLET_AUDIO_FIFO) and to own that FIFO's lifecycle, exactly as
    it already does for the talk FIFO.

    OWLET_TALK_FIFO is still set up so the web-panel "Talk" / lullaby buttons
    work (webapp writes PCM → FIFO → tutk_client sends to camera).

    The ffmpeg flags match the PROVEN :latest pipeline:
      * `-fflags +genpts` — NOT `nobuffer`. `nobuffer` emits RTSP before the
        H.264 SPS/PPS is parsed, so every consumer decodes nothing.
      * generous analyzeduration/probesize (5s/5MB) to lock onto the first IDR.
      * wallclock timestamps so bursty P2P frames don't drift/stutter."""
    envf = "/config/cameras/%s.env" % name
    logf = "/config/tutk-%s.log" % name
    cmd = (
        'set -a; [ -f %(e)s ] && . %(e)s; '
        'D="${TMPDIR:-/tmp}"; mkdir -p "$D" 2>/dev/null; '
        'T="$D/owlet-talk-%(n)s"; rm -f "$T"; mkfifo "$T" 2>/dev/null; '
        # Audio FIFO: tutk_client writes the camera's ADTS AAC frames here and
        # the _audio_source producer reads them. Created before python starts so
        # the audio producer finds it immediately.
        #
        # Deliberately UNLIKE the talk FIFO: created only if absent, and never
        # removed (not here, not in the trap). The audio reader can be parked in
        # open() waiting for the first frame, and rm+mkfifo would swap the inode
        # underneath it -- leaving that ffmpeg blocked forever on an unlinked
        # pipe while tutk_client writes to a new one nobody reads, i.e. audio
        # silently dead until the container restarts. A stable path keeps every
        # relaunch pointing at the same pipe. Leftover bytes are not a hazard:
        # the probe only ever writes whole ADTS frames and the demuxer resyncs
        # on the 0xFFFx sync word.
        'A="$D/owlet-audio-%(n)s"; [ -p "$A" ] || mkfifo "$A" 2>/dev/null; '
        'V="$D/owlet-vol-%(n)s"; '
        '[ -n "$OWLET_SPK_VOL" ] && printf "%%s" "$OWLET_SPK_VOL" > "$V"; '
        'C="$D/owlet-audiocmd-%(n)s"; R="$D/owlet-audioresp-%(n)s"; rm -f "$C" "$R"; '
        'mkdir -p /config/vitals 2>/dev/null; '
        'export OWLET_TALK_FIFO="$T" OWLET_AUDIO_FIFO="$A" OWLET_VOL_FILE="$V" '
        'OWLET_AUDIOCMD_FILE="$C" OWLET_AUDIORESP_FILE="$R" '
        'OWLET_CAM_SENSORS="/config/vitals/cam-%(n)s.json"; '
        # $A (audio FIFO) is intentionally NOT cleaned up here -- see above.
        'trap "rm -f $T $V $C $R" EXIT; '
        'python3 /app/tutk_client.py 2>>%(l)s | '
        'ffmpeg -hide_banner -loglevel warning -fflags +genpts '
        '-use_wallclock_as_timestamps 1 -analyzeduration 5000000 -probesize 5000000 -f h264 -i - '
        '-c:v copy -f rtsp -rtsp_transport tcp {output}'
    ) % {"e": envf, "l": logf, "n": slugify(name)}
    return "exec:bash -c '" + cmd + "'" + EXEC_OPTIONS


# go2rtc options for the two camera sources, appended after the command as
# `#key=value` (go2rtc cuts the source at its first `#`, so the commands
# themselves must never contain one; the tests check that).
#   starttimeout  how long go2rtc waits for the source's first RTSP publish before
#                 it gives up and kills the wrapper. A camera whose single session
#                 is still held needs tutk_client's whole in-process recovery
#                 (15 s to see there is no video + 25 s for the camera to let go +
#                 the reconnect), which does not fit in go2rtc's default (30 s
#                 since 1.9.14; it was 60 s in 1.9.4). The audio source gets the
#                 same budget because it publishes only once the picture is live.
EXEC_START_TIMEOUT = int(os.environ.get("OWLET_EXEC_START_TIMEOUT") or "90")
EXEC_OPTIONS = "#starttimeout=%d" % EXEC_START_TIMEOUT


def audio_filter() -> str:
    """The ffmpeg `-af` chain for the camera audio (always non-empty).

    1. `aresample=async=40:min_hard_comp=0.5:first_pts=0` -- the audio input is
       stamped with the WALL-CLOCK arrival time of each 128 ms AAC frame, and the
       camera's P2P delivery is bursty, so raw timestamps are jittery. The async
       resampler turns that into one continuous, regularly-timestamped sample
       stream. Two numbers matter:

       * `min_hard_comp=0.5`. A "hard" correction inserts silence or throws
         samples away, and by default it fires when a frame's stamp is only
         0.1 s off. Frames are 128 ms long, so ONE frame arriving a little late
         (a Wi-Fi hiccup, then the backlog at once) already tripped it: a hole
         for the late frame, then the next frame trimmed as "early". Measured
         with the simulated camera 2026-12-02: a link that stalls 150-320 ms and
         then delivers the backlog gave 13 holes (2.9 s) in 38 s, frames arriving
         in pairs gave 141; with 0.5 s both give none. Real gaps are still filled,
         because the audio pump writes silent frames into them.
         (Do NOT count holes on the live camera with silencedetect at night: a
         quiet nursery decodes to levels from -50 down to exact zero by itself.
         Use a tone from the simulated camera, or the pump's frame counters.)
       * `async=40`. Up to 0.5 % of gentle stretch/squeeze, so the slow drift
         between the camera's sample clock and ours is absorbed continuously
         instead of building up to a jump. (`async=1`, the old value, means
         almost none.)

    2. gain: the cam's mic is honest but quiet -- measured with someone
       talking in the room, speech peaked at only -16..-22 dBFS over a
       -45..-55 dBFS floor, far below a comfortable phone level. Default
       +10 dB, then a brickwall limiter so a cry can't clip.
       OWLET_AUDIO_GAIN_DB overrides; 0 drops the gain stage (not the
       resampler)."""
    raw = (os.environ.get("OWLET_AUDIO_GAIN_DB") or "10").strip()
    try:
        gain = float(raw)
    except ValueError:
        gain = 10.0
    chain = ["aresample=async=40:min_hard_comp=0.5:first_pts=0"]
    if gain != 0:
        chain.append("volume=%gdB" % gain)
        chain.append("alimiter=limit=0.95")
    # NB: colons inside filter args are fine; a ": " (colon-space) is not --
    # these land in an unquoted YAML scalar (see _audio_source).
    return "-af " + ",".join(chain) + " "


def _audio_source(name: str, stream: str | None = None) -> str:
    """A SECOND go2rtc producer for the same stream, carrying ONLY the camera's
    audio. go2rtc merges the tracks of every source listed under a stream, so
    `owlet: [_exec_source, _audio_source]` serves one H.264 + one AAC track.

    Why a separate producer instead of a second input on the video ffmpeg: see
    _exec_source. In short, this shape makes audio failure structurally unable
    to touch the picture.

    The camera sends AAC-LC 8 kHz mono in ADTS frames (codec_id 0x0088,
    768-byte frames every 128 ms), which `_audio_probe` writes whole into the
    FIFO, so the input side is a plain `-f aac` (ADTS demuxer) read.

    The output is transcoded to Opus, NOT copied, and that is not optional:
    ffmpeg's RTSP muxer refuses AAC that arrived as ADTS --

        [rtsp] AAC with no global headers is currently not supported.
        Could not write header (incorrect codec parameters ?)

    ADTS carries its config per frame instead of as global extradata, and the
    muxer needs that extradata at write_header time. `-bsf:a aac_adtstoasc`
    cannot rescue it either: the filter only derives extradata once the first
    packet flows, which is after the header is due. Copying ADTS is what made
    the first cut of this producer die on launch (the FIFO opened and closed
    three times, and the stream stayed video-only).

    Opus is also what the consumer actually wants: WebRTC cannot carry AAC at
    all, so something has to produce Opus somewhere. Doing it here costs
    ~nothing (8 kHz mono, resampled to Opus' required 48 kHz) and means Frigate
    needs no ffmpeg wrapper for this camera. Frigate's recorder already runs
    `-c:a aac`, so mp4 recordings still get AAC.

    Lifecycle notes:
      * The FIFO is read by audio_pump.py, not by ffmpeg. The pump opens it
        non-blocking, passes real frames through, and writes silent AAC frames
        whenever the camera's audio isn't arriving, so this producer's track
        carries packets from the moment go2rtc launches it — before the session
        is up, during talk-back (the probe stops writing: half-duplex), through a
        reconnect. An advertised-but-silent track is what made Frigate's
        recorder save nothing for 26 minutes on 2026-12-02 (see audio_pump.py).
      * The pump's non-blocking read end still counts as a reader, so
        tutk_client's non-blocking O_WRONLY open succeeds and neither side
        deadlocks.
      * If ffmpeg goes away the pump dies on its next write (it writes at least
        every 128 ms), and if the pump goes away ffmpeg sees EOF: no half of the
        pair can linger as a second reader.
      * Wallclock timestamps, same as the video input, so the two producers
        share one arrival-stamped clock and stay in sync.
      * ONE reader, ever. Every stream object of a camera (the camera's own and
        its 8 spares) carries this producer, and they all read the same FIFO. A
        FIFO hands each chunk to whichever reader gets there first, so two
        readers each get part of the sound. After a spare swap the abandoned
        object keeps its producer alive (go2rtc relaunches it within seconds of a
        kill), so every swap added a reader: measured 2026-12-02 with four of
        them, the stream was 22 s of silence in every 30 s, in ~0.4 s holes.
        `stream` is the object this producer belongs to; it reads only while
        that is the camera's current object (the marker go2rtc_swap_to_spare
        writes; no marker = the camera's own stream), and otherwise waits
        without touching the FIFO."""
    name = slugify(name)   # defense in depth: never interpolate a raw name into bash
    stream = slugify(stream) if stream else name
    cmd = (
        'D="${TMPDIR:-/tmp}"; '
        # Not the current object: wait here, re-checking, and never open the FIFO.
        'M="$D/owlet-audiocur-%(n)s"; S="%(s)s"; '
        'while true; do CUR="%(n)s"; [ -s "$M" ] && read -r CUR < "$M"; '
        '[ "$CUR" = "$S" ] && break; sleep 15; done; '
        # The pump (audio_pump.py) reads the FIFO and never stops: real frames as
        # they come, a silent AAC frame every 128 ms when they don't (session not
        # up yet, talk-back holding the mic, a stalled audio thread). So this
        # producer publishes at once and its track always carries packets — a
        # track that is advertised but silent makes a recorder wait forever.
        # The pump never blocks on the FIFO and doesn't need it to exist yet.
        #
        # NB: no ": " (colon-space) anywhere in this command. These sources are
        # emitted as UNQUOTED YAML scalars, so a colon-space makes the YAML
        # parser read the line as a MAPPING instead of a string -- which breaks
        # the stream, and can take neighbouring config with it.
        'python3 /app/audio_pump.py %(n)s | '
        'ffmpeg -hide_banner -loglevel warning -fflags +genpts '
        '-use_wallclock_as_timestamps 1 -f aac -i - '
        + audio_filter() +
        # lowdelay + 48k mono: Opus' RTP clock rate is always 48 kHz.
        '-c:a libopus -b:a 24k -ar 48000 -ac 1 -application lowdelay '
        '-f rtsp -rtsp_transport tcp {output}'
    ) % {"n": name, "s": stream}
    return "exec:bash -c '" + cmd + "'" + EXEC_OPTIONS


def _overlay_source(name: str) -> str:
    """A SEPARATE on-demand stream `<name>_overlay`: pull the already-running
    clean stream from go2rtc and burn the glass HUD (overlay text file, written
    by vitals_poller) into it. Costs nothing until something actually views it;
    the clean `<name>` stream is never touched. Uses h264_nvenc if the runtime
    has it, else libx264 -tune zerolatency."""
    name = slugify(name)  # defense in depth: never interpolate a raw name into bash
    src = "rtsp://127.0.0.1:%s/%s" % (G_RTSP, name)
    cmd = (
        'OV="/config/vitals/overlay-%(n)s.txt"; mkdir -p /config/vitals 2>/dev/null; '
        '[ -f "$OV" ] || printf " " > "$OV"; '
        'VENC="-c:v libx264 -preset veryfast -tune zerolatency -g 60 -pix_fmt yuv420p"; '
        'ffmpeg -hide_banner -encoders 2>/dev/null | grep -q h264_nvenc && '
        'VENC="-c:v h264_nvenc -preset p2 -tune ll -g 60"; '
        'exec ffmpeg -hide_banner -loglevel warning -fflags nobuffer -flags low_delay '
        '-rtsp_transport tcp -i %(src)s '
        # The filter MUST be double-quoted: `x=(w-tw)/2` contains parentheses,
        # which are bash metacharacters. Unquoted, `bash -c` refused the whole
        # command with "syntax error near unexpected token `('", so this stream
        # never started (go2rtc answered every DESCRIBE with 404). Caught on
        # 2026-09-23 from go2rtc's /api/log. `expansion=none` stops drawtext
        # treating the HUD's "% RH" as a %-expansion ("Stray %" warning per
        # frame); the text never uses %{...} functions.
        '-filter:v "drawtext=fontfile=/app/fonts/DejaVuSans.ttf:textfile=$OV:reload=1'
        ':expansion=none'
        ':fontcolor=white:fontsize=h/26:line_spacing=6:box=1:boxcolor=black@0.40:boxborderw=18'
        ':shadowcolor=black@0.6:shadowx=2:shadowy=2:x=(w-tw)/2:y=h-th-(h/16)" '
        '$VENC -c:a copy -muxdelay 0 -muxpreload 0 -f rtsp -rtsp_transport tcp {output}'
    ) % {"n": name, "src": src}
    return "exec:bash -c '" + cmd + "'"


def render_go2rtc(cameras: list[dict], candidate: str | None = None) -> str:
    lines = [
        "# generated by owlet-bridge from your saved cameras — do not edit by hand.",
        "log:", "  level: info", "",
        "api:", f'  listen: ":{G_HTTP}"', "",
        "rtsp:", f'  listen: ":{G_RTSP}"', "",
        "webrtc:", f'  listen: ":{G_WEBRTC}"',
    ]
    # External WebRTC candidate(s) for sub-second from phones/other hosts. Comes
    # from the saved config (UI field, survives restarts) or the
    # OWLET_WEBRTC_CANDIDATE env var. Value is "<host-ip>:<webrtc host port>".
    cand = (candidate if candidate is not None
            else os.environ.get("OWLET_WEBRTC_CANDIDATE", "")).strip()
    if cand:
        # Validate + YAML-quote each entry so a bad free-text value can't brick
        # the whole go2rtc config (which would survive every restart).
        valid = [c.strip() for c in cand.split(",")
                 if c.strip() and _CAND_RE.match(c.strip())]
        if valid:
            lines.append("  candidates:")
            for c in valid:
                lines.append(f'    - "{c}"')
    lines += ["", "streams:"]
    for cam in cameras:
        nm = slugify(cam.get("name") or "")  # never interpolate a raw name
        lines.append(f"  {nm}:")
        lines.append("    - " + _exec_source(nm))
        # Second producer = camera audio only; go2rtc merges it into this stream.
        # Listed after the video source so video is the stream's first track.
        lines.append("    - " + _audio_source(nm))
        # Never-started identical spares: on a go2rtc fan-out wedge the watchdog /
        # stall supervisor alias the camera name to one of these (see
        # go2rtc_swap_to_spare). Cost nothing until used. Spares must be full
        # replacements, audio included, or a swap would silently drop sound.
        for sp in spare_names(nm):
            lines.append(f"  {sp}:")
            lines.append("    - " + _exec_source(nm))
            lines.append("    - " + _audio_source(nm, stream=sp))
        # Optional glass-HUD variant, on-demand (free unless viewed).
        lines.append(f"  {nm}_overlay:")
        lines.append("    - " + _overlay_source(nm))
    return "\n".join(lines) + "\n"


def generate(account: dict, cameras: list[dict]) -> str:
    """Write per-camera env files + the generated go2rtc config. With no cameras
    yet, still emit a single placeholder `owlet` stream so default URLs resolve."""
    render_cams = cameras or [dict(CAMERA_DEFAULTS, name=DEFAULT_CAM_NAME)]
    os.makedirs(CAM_DIR, exist_ok=True)
    for cam in render_cams:
        _write_env(os.path.join(CAM_DIR, cam["name"] + ".env"), camera_env(account, cam))
    # legacy primary env, for the baked-in single-cam fallback go2rtc.yaml
    _write_env(ENV_PATH, camera_env(account, render_cams[0]))
    # Candidate from the saved config (boot-safe — the Termux base image drops
    # docker -e vars before the app starts) falling back to the env var.
    cand = (account.get("webrtc_candidate") or "").strip() \
        or os.environ.get("OWLET_WEBRTC_CANDIDATE", "")
    _atomic_write(GEN_PATH, render_go2rtc(render_cams, candidate=cand))
    return GEN_PATH



# --------------------------------------------------------------------------- #
# go2rtc self-heal: spare streams + alias swap
# --------------------------------------------------------------------------- #
# go2rtc 1.9.4 could wedge a stream's fan-out (2026-09-12: after a Frigate restart
# it stopped reading the exec producer — 2.6 MB unsent on ffmpeg's socket — kept
# the dead producer listed and never relaunched the exec; only a container restart
# helped). Its API refuses to create exec sources dynamically, but
# PATCH ?name=X&src=<existing stream> aliases X to that stream's object. So every
# camera could get identical, never-started SPARE streams in the generated config,
# and on a wedge the camera's name was pointed at the next unused spare.
#
# OFF by default since 2026-12-02 (OWLET_SPARE_STREAMS=0). The wedge was
# reproduced with the simulated camera in five seconds — in 1.9.4, when a stream's
# last viewer leaves, a ghost viewer stays and the producer is never read again —
# and it does not happen in go2rtc 1.9.15, which this image now ships. Meanwhile
# the spares had a cost of their own: every swap left an abandoned stream object
# behind whose producers go2rtc kept relaunching (four readers on one audio FIFO
# = 22 s of silence in every 30). With no spares a stalled camera is recovered by
# restarting its stream process (watchdog stage 1), then the container (stage 2).
# Set OWLET_SPARE_STREAMS=8 to get the old behaviour back.
SPARE_STREAMS = int(os.environ.get("OWLET_SPARE_STREAMS") or "0")


def spare_names(name: str) -> list[str]:
    return [f"{name}_spare{i}" for i in range(1, SPARE_STREAMS + 1)]


def pick_spare(name: str, streams: dict) -> str | None:
    """First spare of `name` that go2rtc has never handed to a consumer
    (its "consumers" is null until first use; [] afterwards)."""
    for sp in spare_names(name):
        info = streams.get(sp)
        if info is not None and info.get("consumers") is None:
            return sp
    return None


def go2rtc_swap_to_spare(name: str, log=None) -> str | None:
    """Alias go2rtc stream `name` to its next unused spare. Returns the spare
    name on success, None if none are left (caller escalates)."""
    import json as _json
    import urllib.request
    say = log or (lambda m: None)
    if SPARE_STREAMS <= 0:
        return None     # spares are off: the caller restarts the stream process instead
    api = f"http://127.0.0.1:{G_HTTP}/api/streams"
    try:
        streams = _json.load(urllib.request.urlopen(api, timeout=5))
    except Exception as e:  # noqa: BLE001
        say(f"{name}: go2rtc API unreachable ({e})")
        return None
    sp = pick_spare(name, streams)
    if sp is None:
        say(f"{name}: no unused spare go2rtc stream left ({SPARE_STREAMS} configured) — "
            "a container restart is the only reset now")
        return None
    # The spare becomes the camera's one audio reader BEFORE consumers can land on
    # it (its producer checks this marker as it starts); see _audio_source.
    previous = current_audio_stream(name)
    set_current_audio_stream(name, sp)
    try:
        req = urllib.request.Request(f"{api}?name={name}&src={sp}", method="PATCH")
        r = urllib.request.urlopen(req, timeout=5)
        say(f"{name}: go2rtc stream aliased to fresh spare '{sp}' (HTTP {r.status}); "
            "the wedged object is abandoned")
    except Exception as e:  # noqa: BLE001
        set_current_audio_stream(name, previous)
        say(f"{name}: go2rtc alias swap to '{sp}' failed: {e}")
        return None
    # The abandoned object's reader lets go of the FIFO: go2rtc relaunches it, and
    # the relaunch waits at the marker instead of reading.
    stopped = stop_audio_readers(name)
    if stopped:
        say(f"{name}: stopped {stopped} audio reader(s) of the abandoned object")
    return sp


def audio_marker_path(name: str) -> str:
    """Names the go2rtc stream object whose audio producer may read the camera's
    audio FIFO (${TMPDIR:-/tmp}/owlet-audiocur-<name>). Absent = the camera's own."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, f"owlet-audiocur-{slugify(name)}")


def current_audio_stream(name: str) -> str:
    try:
        with open(audio_marker_path(name)) as f:
            return f.read().strip() or slugify(name)
    except OSError:
        return slugify(name)


def set_current_audio_stream(name: str, stream: str) -> None:
    path = audio_marker_path(name)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(slugify(stream) + "\n")
        os.replace(tmp, path)       # never a half-written or empty marker
    except OSError:
        pass


def reset_audio_markers() -> None:
    """Container start: go2rtc is fresh, every camera's own stream is current."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    try:
        for entry in os.listdir(tmp):
            if entry.startswith("owlet-audiocur-"):
                os.unlink(os.path.join(tmp, entry))
    except OSError:
        pass


def _is_audio_reader(argv: list[bytes], name: str) -> bool:
    """Is this process reading camera `name`'s audio FIFO? The pump
    (`python3 /app/audio_pump.py <name>`), or — images before the pump — an
    ffmpeg with the FIFO as its input."""
    if not argv or not argv[0]:
        return False
    exe = os.path.basename(argv[0])
    slug = slugify(name).encode()
    if exe.startswith(b"python"):
        for i, a in enumerate(argv[1:-1], start=1):
            if os.path.basename(a) == b"audio_pump.py":
                return argv[i + 1] == slug
        return False
    if exe == b"ffmpeg":
        needle = b"owlet-audio-" + slug
        return any(a.endswith(needle) for a in argv)
    return False


def audio_reader_pids(name: str) -> list[int]:
    """PIDs of every process reading this camera's audio FIFO (should be ONE)."""
    found = []
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if _is_audio_reader(argv, name):
            found.append(int(pid))
    return found


def stop_audio_readers(name: str) -> int:
    """SIGTERM every reader of this camera's audio FIFO. go2rtc relaunches the
    producers; only the current object's gets past the marker."""
    import signal
    count = 0
    for pid in audio_reader_pids(name):
        try:
            os.kill(pid, signal.SIGTERM)
            count += 1
        except OSError:
            pass
    return count


def camera_names(cfg: dict | None = None) -> list[str]:
    cfg = cfg or load_config()
    return [c["name"] for c in cfg.get("cameras") or []] or [DEFAULT_CAM_NAME]


def streamable_names(cfg: dict | None = None) -> list[str]:
    """Cameras whose exec can actually connect: a saved UID, or a DSN plus an
    account login it can turn into a key. Unlike camera_names() this does NOT
    fall back to the placeholder `owlet` stream — the keepalive and the watchdog
    use it so a fresh install with no camera yet is left alone instead of
    spawning a failing exec every few seconds / restarting the container."""
    cfg = cfg if cfg is not None else load_config()
    have_login = bool(cfg.get("email") and cfg.get("password"))
    return [c["name"] for c in (cfg.get("cameras") or [])
            if c.get("name") and (c.get("uid") or (c.get("camera_dsn") and have_login))]


# Drag-and-drop lullaby/sound MP3s live here; persisted with the config.
SOUNDS_DIR = os.path.join(CONFIG_DIR, "sounds")


def talk_fifo_path(name: str) -> str:
    """The FIFO tutk_client reads talk/sound audio from — same path the generated
    exec creates (${TMPDIR:-/tmp}/owlet-talk-<name>)."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-talk-" + name)


def stream_ready(name: str) -> bool:
    """Is this camera's tutk_client session up? The generated exec creates the
    talk FIFO (rm + mkfifo) *before* it starts tutk_client and removes it in its
    EXIT trap, so the FIFO's existence tracks the session exactly. This is the
    signal every control-plane endpoint should gate on.

    It must NOT be the audiocmd/audioresp files: the exec `rm -f`s those at
    every start and nothing recreates them until the first request is written,
    so gating on their existence made the native sound machine, device info,
    LED and live-volume endpoints answer "camera isn't streaming yet" forever
    while the camera was plainly streaming (found 2026-09-23)."""
    return os.path.exists(talk_fifo_path(name))


def audio_fifo_path(name: str) -> str:
    """The FIFO tutk_client writes the camera's received ADTS AAC into, and the
    audio producer reads from — same path the generated exec creates
    (${TMPDIR:-/tmp}/owlet-audio-<name>)."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-audio-" + name)


def video_beat_path(name: str) -> str:
    """Heartbeat file tutk_client touches about once a second while it forwards
    video frames (${TMPDIR:-/tmp}/owlet-video-<name>)."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-video-" + name)


def video_beat_age(name: str, now: float | None = None) -> float | None:
    """Seconds since the last forwarded video frame, or None if there never was one."""
    import time as _time
    try:
        return max(0.0, (now if now is not None else _time.time()) - os.stat(video_beat_path(name)).st_mtime)
    except OSError:
        return None


def vol_file_path(name: str) -> str:
    """The file the UI writes the desired 0-100 speaker volume into; tutk_client's
    _volume_thread watches it (${TMPDIR:-/tmp}/owlet-vol-<name>)."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-vol-" + name)


def audiocmd_file_path(name: str) -> str:
    """Native audio-player request file the UI writes JSON commands into."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-audiocmd-" + name)


def audioresp_file_path(name: str) -> str:
    """Native audio-player response file tutk_client writes the camera reply into."""
    tmp = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmp, "owlet-audioresp-" + name)


# Per-camera room-sensor sidecar (temp/humidity/noise/brightness/motion/sound),
# written by tutk_client from the TUTK frame info + GetRealtimeData IOCTL.
VITALS_DIR = os.path.join(CONFIG_DIR, "vitals")


def cam_sensors_path(name: str) -> str:
    return os.path.join(VITALS_DIR, "cam-" + name + ".json")
