#!/usr/bin/env python3
"""
xmdl - download recordings from a Xiongmai (XMEye / Sofia firmware) NVR over the LAN.

Talks the device's native DVRIP/NetSDK protocol (TCP 34567), the same protocol the
XMEye app uses -- just directly, instead of tunnelled through the cloud relay.
No third-party Python packages needed. ffmpeg is used (if on PATH) to turn the
NVR's proprietary .h264 container into normal .mp4 files.

Examples (set XM_HOST to the NVR's IP, or pass --host before the command)
    python xmdl.py info
    python xmdl.py list     --from "2026-11-28" --to "2026-11-29"
    python xmdl.py download --from "2026-11-28 18:00" --to "2026-11-28 20:00" --channels 1,3
    python xmdl.py convert  recording.h264
    python xmdl.py synctime

Password: set XM_PASS in the environment, pass --password, or you will be prompted.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

DEFAULT_HOST = os.environ.get("XM_HOST", "")
DEFAULT_PORT = int(os.environ.get("XM_PORT", "34567"))

# ---------------------------------------------------------------------------
# DVRIP protocol
# ---------------------------------------------------------------------------
# 20-byte header: magic 0xFF, version, 2 reserved, session id, sequence,
# total packets, current packet, message id, payload length (little endian).
HDR = struct.Struct("<BB2xIIBBHI")

MSG_LOGIN = 1000
MSG_KEEPALIVE = 1006
MSG_SYSINFO = 1020
MSG_CONFIG_SET = 1040
MSG_CONFIG_GET = 1042
MSG_PLAYBACK = 1420      # OPPlayBack: DownloadStart / DownloadStop
MSG_PLAYBACK_CLAIM = 1424
MSG_FILE_QUERY = 1440    # OPFileQuery
MSG_TIME_SET = 1450      # OPTimeSetting
MSG_TIME_QUERY = 1452    # OPTimeQuery
MSG_NET_KEYBOARD = 1550  # OPNetKeyboard (remote key presses on the local GUI)

OK_CODES = {100, 150}
RESTART_CODES = {150, 602, 603}   # setting saved, takes effect after a reboot
RET_TEXT = {
    100: "OK", 101: "unknown error", 102: "unsupported", 103: "illegal request",
    104: "user already logged in", 105: "user not logged in",
    106: "wrong username or password", 107: "no permission", 108: "timeout",
    109: "search failed / no file found", 117: "message format error",
    119: "no file found", 150: "OK, restart required",
    203: "wrong password", 205: "user locked", 206: "user blacklisted",
    602: "saved, restart required", 603: "saved, reboot required", 605: "not supported", 607: "config does not exist",
}


class DVRIPError(Exception):
    pass


class Cancelled(Exception):
    """Raised by Client.download when another thread called Client.abort()."""


def sofia_hash(password: str) -> str:
    """Xiongmai's password 'MD5': md5 -> pairs of bytes summed mod 62 -> base62 char."""
    md5 = hashlib.md5(password.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(a + b) % 62] for a, b in zip(md5[::2], md5[1::2]))


def ret_str(code) -> str:
    return f"{code} ({RET_TEXT.get(code, '?')})"


class Client:
    def __init__(self, host, port=DEFAULT_PORT, user="admin", password="",
                 timeout=15.0, verbose=False):
        self.host, self.port = host, port
        self.user, self.password = user, password
        self.timeout = timeout
        self.verbose = verbose
        self.log = None            # callable(str) for the verbose trace; default prints to stderr
        self._aborted = False
        self.sock: socket.socket | None = None
        self.session = 0
        self.seq = 0
        self.alive_interval = 20
        self._wlock = threading.Lock()
        self._stop = threading.Event()
        self._ka_thread: threading.Thread | None = None

    # -- low level ---------------------------------------------------------
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError:
            pass

    def close(self):
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def abort(self):
        """Cancel whatever this client is doing, from any thread. A running download()
        raises Cancelled and deletes its .part file. The client can't be reused."""
        self._aborted = True
        s = self.sock
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)    # wakes a recv blocked in another thread
            except OSError:
                pass
        self.close()

    @property
    def aborted(self) -> bool:
        return self._aborted

    def _trace(self, msg: str):
        if self.log:
            self.log(msg)
        else:
            print(msg, file=sys.stderr)

    def __enter__(self):
        self.connect()
        self.login()
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def sid(self) -> str:
        return f"0x{self.session:08X}"

    def send(self, msgid: int, payload):
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\x0a\x00"
        else:
            body = payload or b""
        with self._wlock:
            pkt = HDR.pack(0xFF, 0, self.session, self.seq, 0, 0, msgid, len(body)) + body
            self.seq += 1
            if self.verbose:
                shown = b"(login, credentials not shown)" if msgid == MSG_LOGIN else body[:300]
                self._trace(f"  -> {msgid} {shown!r}")
            self.sock.sendall(pkt)

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            r = self.sock.recv_into(view[got:], n - got)
            if r == 0:
                raise DVRIPError("connection closed by NVR")
            got += r
        return bytes(buf)

    def recv_packet(self):
        h = self._recv_exact(HDR.size)
        magic, ver, sess, seq, total, cur, msgid, length = HDR.unpack(h)
        if magic != 0xFF:
            raise DVRIPError(f"bad packet magic 0x{magic:02X} (stream out of sync)")
        data = self._recv_exact(length) if length else b""
        return msgid, data

    @staticmethod
    def parse_json(data: bytes):
        txt = data.rstrip(b"\x00").rstrip(b"\x0a").rstrip(b"\x00")
        return json.loads(txt.decode("utf-8", "replace"))

    def request(self, msgid: int, payload, reply_id: int | None = None):
        """Send a JSON command and wait for its JSON reply (msgid + 1)."""
        self.send(msgid, payload)
        want = reply_id if reply_id is not None else msgid + 1
        while True:
            rid, data = self.recv_packet()
            if self.verbose:
                self._trace(f"  <- {rid} {data[:300]!r}")
            if rid == want:
                return self.parse_json(data) if data else {}
            if rid == MSG_KEEPALIVE + 1:
                continue
            # anything else unexpected: ignore but keep looking

    # -- session -----------------------------------------------------------
    def login(self):
        r = self.request(MSG_LOGIN, {
            "EncryptType": "MD5",
            "LoginType": "DVRIP-Web",
            "PassWord": sofia_hash(self.password),
            "UserName": self.user,
        })
        if r.get("Ret") not in OK_CODES:
            raise DVRIPError(f"login failed: {ret_str(r.get('Ret'))}")
        self.session = int(r["SessionID"], 16)
        self.alive_interval = int(r.get("AliveInterval", 20) or 20)
        self._ka_thread = threading.Thread(target=self._keepalive, daemon=True)
        self._ka_thread.start()
        return r

    def _keepalive(self):
        # Replies (1007) are skipped by whoever is reading the socket.
        while not self._stop.wait(max(5, self.alive_interval - 5)):
            try:
                self.send(MSG_KEEPALIVE, {"Name": "KeepAlive", "SessionID": self.sid})
            except OSError:
                return

    # -- commands ----------------------------------------------------------
    def get_config(self, name: str):
        r = self.request(MSG_CONFIG_GET, {"Name": name, "SessionID": self.sid})
        if r.get("Ret") not in OK_CODES:
            raise DVRIPError(f"get {name} failed: {ret_str(r.get('Ret'))}")
        return r.get(name)

    def set_config(self, name: str, value):
        r = self.request(MSG_CONFIG_SET, {"Name": name, name: value, "SessionID": self.sid})
        if r.get("Ret") in RESTART_CODES:
            self.restart_needed = True
        elif r.get("Ret") not in OK_CODES:
            raise DVRIPError(f"set {name} failed: {ret_str(r.get('Ret'))}")
        return r

    def set_config_key(self, section: str, key: str, value):
        """Change one key: read the whole section, modify it, write it all back (the
        section holds other settings too, e.g. the IP config). Returns the old value."""
        cfg = self.get_config(section)
        old = cfg.get(key)
        if old != value:
            cfg[key] = value
            self.set_config(section, cfg)
        return old

    def system_info(self):
        r = self.request(MSG_SYSINFO, {"Name": "SystemInfo", "SessionID": self.sid})
        return r.get("SystemInfo", r)

    def get_time(self):
        r = self.request(MSG_TIME_QUERY, {"Name": "OPTimeQuery", "SessionID": self.sid})
        return r.get("OPTimeQuery")

    def set_time(self, when: dt.datetime):
        r = self.request(MSG_TIME_SET, {"Name": "OPTimeSetting",
                                        "OPTimeSetting": when.strftime("%Y-%m-%d %H:%M:%S"),
                                        "SessionID": self.sid})
        if r.get("Ret") not in OK_CODES:
            raise DVRIPError(f"set time failed: {ret_str(r.get('Ret'))}")

    def press_key(self, key: str, hold: float = 0.08):
        """Press a front-panel/IR-remote key on the NVR's local GUI (network keyboard).
        Key names from the firmware's table: 0-16, 10Plus, Up, Down, Left, Right, Enter, Esc,
        Menu, Func, Shift, PageUp, PageDown, Play, Pause, Stop, Fast, Slow, Next, Prev, Back,
        Record, Search, Info, Alarm, Address, Backup, SPLIT, SPLIT1/4/8/9/16/25/32, ShutDown, PTZ."""
        for status in ("KeyDown", "KeyUp"):
            r = self.request(MSG_NET_KEYBOARD, {"Name": "OPNetKeyboard",
                                                "OPNetKeyboard": {"Status": status, "Value": key},
                                                "SessionID": self.sid})
            if r.get("Ret") not in OK_CODES:
                raise DVRIPError(f"key {key} {status} refused: {ret_str(r.get('Ret'))}")
            if status == "KeyDown":
                time.sleep(hold)

    def query_files(self, channel: int, begin: str, end: str, event="*", ftype="h264"):
        """OPFileQuery returns at most 64 entries per call; page through by BeginTime."""
        found: dict[str, dict] = {}
        cur = begin
        while True:
            r = self.request(MSG_FILE_QUERY, {
                "Name": "OPFileQuery",
                "OPFileQuery": {
                    "BeginTime": cur, "EndTime": end, "Channel": channel,
                    "DriverTypeMask": "0x0000FFFF", "Event": event,
                    "StreamType": "0x00000000", "Type": ftype,
                },
                "SessionID": self.sid,
            })
            if r.get("Ret") != 100:
                break
            page = r.get("OPFileQuery") or []
            new = 0
            for f in page:
                if f.get("FileName") and f["FileName"] not in found:
                    found[f["FileName"]] = f
                    new += 1
            if len(page) < 64 or new == 0:
                break
            cur = page[-1]["BeginTime"]
        files = sorted(found.values(), key=lambda f: f["BeginTime"])
        for f in files:
            f["_channel"] = channel
        return files

    def download(self, finfo: dict, out_path: str | None, progress=None, stall_timeout=60.0,
                 start: str | None = None, end: str | None = None, max_seconds: float | None = None,
                 on_chunk=None):
        """Stream one recording file to out_path (raw NVR container).

        start/end narrow the request to part of the file (honoured if the firmware supports it).
        max_seconds stops early (benchmarking); out_path=None discards the data.
        Returns bytes received. Raises Cancelled (and removes the .part file) if abort() was
        called from another thread.
        """
        part = (out_path + ".part") if out_path else None
        try:
            if self._aborted:
                raise Cancelled()
            return self._download(finfo, out_path, progress, stall_timeout, start, end,
                                  max_seconds, on_chunk)
        except (OSError, DVRIPError, AttributeError, ValueError) as e:
            # AttributeError/ValueError: abort() closed the socket under us.
            if not self._aborted:
                raise
            raise Cancelled() from e
        finally:
            if self._aborted and part:
                try:
                    os.remove(part)
                except OSError:
                    pass

    def _download(self, finfo, out_path, progress, stall_timeout, start, end, max_seconds, on_chunk):
        params = {"PlayMode": "ByName", "FileName": finfo["FileName"], "StreamType": 0,
                  "Value": 0, "TransMode": "TCP"}
        t_start, t_end = start or finfo["BeginTime"], end or finfo["EndTime"]

        def op(action):
            return {"Name": "OPPlayBack",
                    "OPPlayBack": {"Action": action, "Parameter": params,
                                   "StartTime": t_start, "EndTime": t_end},
                    "SessionID": self.sid}

        r = self.request(MSG_PLAYBACK_CLAIM, op("Claim"))
        if r.get("Ret") not in OK_CODES:
            raise DVRIPError(f"playback claim refused: {ret_str(r.get('Ret'))}")

        self.send(MSG_PLAYBACK, op("DownloadStart"))
        self.sock.settimeout(stall_timeout)
        part = (out_path + ".part") if out_path else os.devnull
        received = 0
        seen_ids: dict[int, int] = {}
        t0 = time.time()
        stopped_early = False
        try:
            with open(part, "wb", buffering=1024 * 1024) as fh:
                while True:
                    if max_seconds is not None and time.time() - t0 > max_seconds:
                        stopped_early = True
                        break
                    rid, data = self.recv_packet()
                    seen_ids[rid] = seen_ids.get(rid, 0) + 1
                    if rid == MSG_KEEPALIVE + 1:
                        continue
                    if rid == MSG_PLAYBACK + 1:     # JSON reply to DownloadStart
                        try:
                            j = self.parse_json(data)
                        except ValueError:
                            j = None
                        if isinstance(j, dict) and "Ret" in j:
                            if j["Ret"] not in OK_CODES:
                                raise DVRIPError(f"download refused: {ret_str(j['Ret'])}")
                            continue
                    if not data:                     # zero-length chunk = end of file
                        break
                    fh.write(data)
                    received += len(data)
                    if progress:
                        progress(len(data))
                    if on_chunk:
                        on_chunk(len(data), time.time())
        finally:
            if self.sock:
                self.sock.settimeout(self.timeout)
            if self.verbose:
                self._trace(f"  message ids seen during download: {seen_ids}")
        if stopped_early:
            # Data is still in flight; the cleanest stop is to drop the connection.
            try:
                self.send(MSG_PLAYBACK, op("DownloadStop"))
            except OSError:
                pass
            self.close()
            return received
        # Tell the NVR we're done and swallow its reply (and any stray data).
        try:
            self.send(MSG_PLAYBACK, op("DownloadStop"))
            self.sock.settimeout(5)
            while True:
                rid, _ = self.recv_packet()
                if rid == MSG_PLAYBACK + 1:
                    break
        except (socket.timeout, OSError, DVRIPError):
            pass
        finally:
            if self.sock:
                self.sock.settimeout(self.timeout)
        if out_path:
            os.replace(part, out_path)
        return received


# ---------------------------------------------------------------------------
# XM container -> MP4
# ---------------------------------------------------------------------------
# The NVR stores/streams video as a sequence of frames, each with a small header:
#   00 00 01 FC  I-frame : media(1) fps(1) w/8(1) h/8(1) datetime(4) len(4) + data
#   00 00 01 FD  P-frame : len(4) + data
#   00 00 01 FA  audio   : codec(1) rate(1) len(2) + data     (codec 0x0E = G.711 A-law)
#   00 00 01 F9  info    : type(1) ?(1) len(2) + data
#   00 00 01 FE  picture : same 16-byte header as FC
# Video payloads are plain Annex-B H.264/H.265, so stripping the headers yields an
# elementary stream ffmpeg can mux without re-encoding.
FRAME_TYPES = {0xF9, 0xFA, 0xFC, 0xFD, 0xFE}
VCODEC = {1: "mpeg4", 2: "h264", 3: "hevc"}


def xm_datetime(v: int):
    try:
        return dt.datetime(((v >> 26) & 0x3F) + 2000, (v >> 22) & 0xF, (v >> 17) & 0x1F,
                           (v >> 12) & 0x1F, (v >> 6) & 0x3F, v & 0x3F)
    except ValueError:
        return None


H264_PROFILES = {44, 66, 77, 83, 86, 88, 100, 110, 118, 122, 128, 244}


def guess_codec(es: bytes):
    """Identify H.264 / H.265 from the parameter sets an I-frame starts with. Only
    parameter-set NAL headers are trusted: slice data alone gives false matches."""
    for m in re.finditer(rb"\x00\x00\x01(..)", es[:1 << 20], re.S):
        b0, b1 = m.group(1)
        if not b0 & 0x81 and (b0 >> 1) & 0x3F in (32, 33, 34) and b1 == 0x01:
            return "hevc"     # VPS/SPS/PPS: layer 0, temporal id 1
        if b0 & 0x1F == 7 and not b0 & 0x80 and b0 & 0x60 and b1 in H264_PROFILES:
            return "h264"     # SPS followed by a known profile_idc
    return None


def demux_xm(src: str, video_out: str, audio_out: str):
    with open(src, "rb") as fh:
        data = fh.read()
    n = len(data)
    i = 0
    info = {"codec": None, "fps": None, "width": None, "height": None,
            "frames": 0, "audio_bytes": 0, "skipped": 0, "lead_dropped": 0, "ikeys": []}
    # A time-ranged download starts mid-stream: frames before the first I-frame can't be
    # decoded (no parameter sets) and make ffmpeg misdetect the stream, so drop them, and
    # the audio from the same stretch to keep sync.
    started = False
    with open(video_out, "wb") as vf, open(audio_out, "wb") as af:
        while i + 8 <= n:
            if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1 and data[i + 3] in FRAME_TYPES:
                t = data[i + 3]
                if t in (0xFC, 0xFE):
                    if i + 16 > n:
                        break
                    media, fps, w, h, dtv, ln = struct.unpack_from("<BBBBII", data, i + 4)
                    hl = 16
                else:
                    if t == 0xFD:
                        (ln,) = struct.unpack_from("<I", data, i + 4)
                        media = None
                    else:
                        media, _x, ln = struct.unpack_from("<BBH", data, i + 4)
                    hl = 8
                if ln > 8 * 1024 * 1024:          # implausible -> false sync, resync
                    i += 1
                    continue
                end = i + hl + ln
                if end > n:                        # truncated last frame
                    break
                payload = data[i + hl:end]
                if t == 0xFC:
                    started = True
                    # This NVR writes e.g. 0x13 for H.265; trust the parameter sets first.
                    info["codec"] = (info["codec"] or guess_codec(payload)
                                     or VCODEC.get(media) or VCODEC.get(media & 0x0F))
                    if fps:
                        info["fps"] = fps
                    info["width"], info["height"] = w * 8, h * 8
                    stamp = xm_datetime(dtv)
                    if stamp:
                        info["ikeys"].append((info["frames"], stamp))
                if not started and t in (0xFD, 0xFA):
                    info["lead_dropped"] += 1
                elif t in (0xFC, 0xFD):
                    vf.write(payload)
                    info["frames"] += 1
                elif t == 0xFA and media == 0x0E:
                    af.write(payload)
                    info["audio_bytes"] += len(payload)
                i = end
            else:
                j = data.find(b"\x00\x00\x01", i + 1)
                while j != -1 and (j + 3 >= n or data[j + 3] not in FRAME_TYPES):
                    j = data.find(b"\x00\x00\x01", j + 1)
                if j == -1:
                    info["skipped"] += n - i
                    break
                info["skipped"] += j - i
                i = j
    if not info["codec"]:
        with open(video_out, "rb") as vf:
            info["codec"] = guess_codec(vf.read(1 << 20)) or "h264"
    # Effective frame rate from the wall-clock stamps on I-frames (cameras often
    # deliver fewer frames than configured; using the real rate keeps time right).
    keys = info["ikeys"]
    info["start"] = keys[0][1] if keys else None
    if len(keys) >= 2:
        (f0, t0), (f1, t1) = keys[0], keys[-1]
        span = (t1 - t0).total_seconds()
        if span >= 60 and f1 > f0:    # stamps have 1 s resolution; need a long span
            info["fps_eff"] = (f1 - f0) / span
    return info


FFMPEG_PATH: str | None = None     # set by a GUI to override the PATH lookup


def find_ffmpeg():
    if FFMPEG_PATH and os.path.isfile(FFMPEG_PATH):
        return FFMPEG_PATH
    return shutil.which("ffmpeg")


def convert_to_mp4(src: str, dst: str, audio=True, keep_temp=False, quiet=False):
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH")
    tmpdir = tempfile.mkdtemp(prefix="xmdl_", dir=os.path.dirname(os.path.abspath(dst)) or None)
    try:
        ves, aes = os.path.join(tmpdir, "video.es"), os.path.join(tmpdir, "audio.alaw")
        info = demux_xm(src, ves, aes)
        if info["frames"] == 0:
            raise RuntimeError("no video frames found in file")
        fps = info.get("fps_eff") or info["fps"] or 25
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-fflags", "+genpts", "-framerate", f"{fps:.4f}", "-f", info["codec"], "-i", ves]
        use_audio = audio and info["audio_bytes"] > 0
        if use_audio:
            cmd += ["-f", "alaw", "-ar", "8000", "-ac", "1", "-i", aes]
        cmd += ["-map", "0:v:0"]
        if use_audio:
            # End with the video. (-shortest would also do it, but ffmpeg 6 drops the last
            # ~10 s of audio with it: its -shortest_buf_duration default.)
            cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "48k", "-t", f"{info['frames'] / fps:.3f}"]
        cmd += ["-c:v", "copy"]
        if info["codec"] == "hevc":
            cmd += ["-tag:v", "hvc1"]       # lets QuickTime / Apple devices play it
        if info["start"]:
            cmd += ["-metadata", "creation_time=" + info["start"].isoformat()]
        out = os.path.join(tmpdir, "out.mp4")   # moved into place only when complete
        cmd += ["-movflags", "+faststart", out]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            msg = r.stderr.decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(f"ffmpeg failed ({r.returncode}): {msg[-1] if msg else 'no output'}")
        os.replace(out, dst)
        if not quiet:
            print(f"    {os.path.basename(dst)}: {info['codec']} {info['width']}x{info['height']} "
                  f"{info['frames']} frames @ {fps:.2f} fps"
                  + (f", audio {info['audio_bytes'] / 8000:.0f}s" if use_audio else "")
                  + (f", skipped {info['skipped']} junk bytes" if info["skipped"] else ""))
        return info
    finally:
        if not keep_temp:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------
def parse_time(s: str, end=False) -> str:
    s = s.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            t = dt.datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d" and end:
                t = t.replace(hour=23, minute=59, second=59)
            return t.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"cannot parse time '{s}' (use YYYY-MM-DD [HH:MM[:SS]])")


def file_size_bytes(f: dict) -> int:
    try:
        return int(str(f.get("FileLength", "0")), 16) * 1024    # NVR reports KiB, in hex
    except ValueError:
        return 0


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def event_of(fname: str) -> str:
    m = re.search(r"\[([A-Z])\]", fname)
    return {"R": "regular", "M": "motion", "A": "alarm", "H": "manual"}.get(m.group(1), m.group(1)) if m else "?"


def safe_name(f: dict) -> str:
    b = f.get("_start", f["BeginTime"]).replace(":", "").replace(" ", "_").replace("-", "")
    e = f.get("_end", f["EndTime"]).split(" ")[-1].replace(":", "")
    return f"ch{f['_channel'] + 1:02d}_{b}-{e}_{event_of(f['FileName'])}"


def channel_count(cli: Client) -> int:
    try:
        si = cli.system_info()
        n = int(si.get("VideoInChannel", 0) or 0) + int(si.get("DigChannel", 0) or 0)
        return n or 4
    except Exception:
        return 4


def resolve_channels(arg: str | None, cli: Client):
    if arg:
        return [int(x) - 1 for x in arg.split(",") if x.strip()]
    return list(range(channel_count(cli)))


def get_password(args):
    if args.password is not None:
        return args.password
    if "XM_PASS" in os.environ:
        return os.environ["XM_PASS"]
    return getpass.getpass(f"NVR password for '{args.user}' (empty if none): ")


def make_client(args) -> Client:
    return Client(args.host, args.port, args.user, args.password, verbose=args.verbose)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_info(args):
    with make_client(args) as c:
        si = c.system_info()
        for k in ("DeviceModel", "HardWare", "SoftWareVersion", "BuildTime", "SerialNo",
                  "VideoInChannel", "DigChannel", "VideoOutChannel", "AlarmInChannel"):
            if k in si:
                print(f"{k:16} {si[k]}")
        try:
            print(f"{'DeviceTime':16} {c.get_time()}   (PC: {dt.datetime.now():%Y-%m-%d %H:%M:%S})")
        except Exception:
            pass
        for name in ("NetWork.NetCommon", "NetWork.Nat"):
            try:
                v = c.get_config(name)
                if name.endswith("NetCommon"):
                    print(f"{'HighSpeedDL':16} {v.get('UseHSDownLoad')}   TCPMaxConn {v.get('TCPMaxConn')}")
                else:
                    print(f"{'CloudNAT':16} enabled={v.get('NatEnable')} server={v.get('Addr')}")
            except Exception as e:
                print(f"{name}: {e}")


def collect(args, c: Client):
    begin, end = args.begin, args.end
    files = []
    for ch in resolve_channels(args.channels, c):
        files += c.query_files(ch, begin, end, event=args.event)
    files.sort(key=lambda f: (f["BeginTime"], f["_channel"]))
    return files


def cmd_list(args):
    with make_client(args) as c:
        files = collect(args, c)
    total = 0
    for f in files:
        sz = file_size_bytes(f)
        total += sz
        print(f"ch{f['_channel'] + 1:<3} {f['BeginTime']} -> {f['EndTime'].split(' ')[-1]}  "
              f"{human(sz):>10}  {event_of(f['FileName']):8} {f['FileName']}")
    print(f"\n{len(files)} files, {human(total)} total")


class Progress:
    def __init__(self, total_bytes, total_files):
        self.total, self.files = total_bytes, total_files
        self.done_bytes = 0
        self.done_files = 0
        self.t0 = time.time()
        self.lock = threading.Lock()
        self.last = 0.0

    def add(self, n):
        with self.lock:
            self.done_bytes += n
            now = time.time()
            if now - self.last > 0.5:
                self.last = now
                self.draw()

    def draw(self, final=False):
        el = max(time.time() - self.t0, 1e-6)
        rate = self.done_bytes / el
        pct = f"{100 * self.done_bytes / self.total:5.1f}%" if self.total else "     "
        eta = ""
        if rate > 0 and self.total > self.done_bytes and not final:
            eta = f" ETA {int((self.total - self.done_bytes) / rate // 60)}m{int((self.total - self.done_bytes) / rate % 60):02d}s"
        sys.stdout.write(f"\r  {pct} {human(self.done_bytes)} / {human(self.total)}  "
                         f"{human(rate)}/s  files {self.done_files}/{self.files}{eta}      ")
        if final:
            sys.stdout.write("\n")
        sys.stdout.flush()


TIME_FMT = "%Y-%m-%d %H:%M:%S"


class DownloadItem:
    """One recording in a download run. `status` goes queued -> downloading ->
    (converting ->) done, or ends as failed / cancelled."""

    def __init__(self, finfo: dict, base: str, convert_only=False):
        self.finfo = finfo
        self.base = base                    # output path without extension
        self.raw = base + ".h264"
        self.convert_only = convert_only    # raw file already on disk, only needs mp4
        self.size_est = int(file_size_bytes(finfo) * finfo.get("_frac", 1))
        self.status = "queued"
        self.received = 0
        self.error: str | None = None
        self.output: str | None = None

    @property
    def name(self) -> str:
        return os.path.basename(self.base)

    @property
    def trimmed(self) -> bool:
        return "_start" in self.finfo


def plan_downloads(files, out_dir, window=None, want_mp4=True, trim_below=0.35,
                   overwrite=False, skip_outside=True):
    """Decide what to fetch. Returns (items, n_already_present).

    window=(begin, end) as "YYYY-MM-DD HH:MM:SS": only that part of each file is requested,
    but only if it is under `trim_below` of the file (time-ranged requests are served
    ~2.5x slower, bench: 0.43 vs 1.04 MB/s). trim_below=0 disables trimming. Files with
    no overlap are skipped (skip_outside) or fetched whole. Existing outputs are skipped
    unless overwrite; a raw .h264 left without its .mp4 is only converted.
    """
    items, present = [], 0
    for f in files:
        f = dict(f)        # trimming annotates the dict; don't touch the caller's copy
        if window:
            s, e = max(f["BeginTime"], window[0]), min(f["EndTime"], window[1])
            fb, fe = (dt.datetime.strptime(x, TIME_FMT) for x in (f["BeginTime"], f["EndTime"]))
            sb, se = (dt.datetime.strptime(x, TIME_FMT) for x in (s, e))
            full = max((fe - fb).total_seconds(), 1)
            part = (se - sb).total_seconds()
            if part <= 0:
                if skip_outside:
                    continue
            elif full - part > 5 and part / full < trim_below:
                f["_start"], f["_end"] = s, e
                f["_frac"] = part / full
        base = os.path.join(out_dir, safe_name(f))
        final = base + (".mp4" if want_mp4 else ".h264")
        # (a 0-byte file is what an interrupted or failed conversion used to leave behind)
        if os.path.exists(final) and os.path.getsize(final) > 0 and not overwrite:
            present += 1
            continue
        convert_only = want_mp4 and not overwrite and os.path.exists(base + ".h264")
        items.append(DownloadItem(f, base, convert_only))
    return items, present


class Downloader:
    """Parallel download queue: one logged-in connection per worker, each pulling the
    next file from a shared queue. Workers the NVR refuses (connection limit, ~10 in
    total incl. XMEye/web) bow out quietly. MP4 conversion runs on its own thread so
    connections stay busy. Thread-safe progress: read done_bytes / total_bytes, or pass
    on_bytes(n) (called per 32 KB chunk on a worker thread, n < 0 when a retry rolls back)
    and on_item(item) (called on status changes, from worker or converter threads).
    """

    def __init__(self, make_client, items, jobs=8, retries=2, want_mp4=True, keep_raw=False,
                 audio=True, on_bytes=None, on_item=None):
        self.make_client = make_client
        self.items = list(items)
        self.jobs = max(1, jobs)
        self.retries = retries
        self.want_mp4 = want_mp4
        self.keep_raw = keep_raw
        self.audio = audio
        self.on_bytes = on_bytes
        self.on_item = on_item
        self.total_bytes = sum(i.size_est for i in self.items if not i.convert_only)
        self.done_bytes = 0
        self.live = 0                  # connections currently logged in
        self.max_live = 0
        self.refused: list[str] = []
        self.errors: list[str] = []
        self.t0 = 0.0
        self.t_dl_end = 0.0            # when the last download finished (conversion may go on)
        self._lock = threading.Lock()
        self._active: set[Client] = set()
        self._cancel = threading.Event()

    # -- control -----------------------------------------------------------
    def cancel(self):
        self._cancel.set()
        with self._lock:
            active = list(self._active)
        for c in active:
            c.abort()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # -- internals ---------------------------------------------------------
    def _set(self, item, status, error=None):
        item.status = status
        if error:
            item.error = error
            with self._lock:
                self.errors.append(f"{item.name}: {error}")
        if self.on_item:
            self.on_item(item)

    def _add(self, item, n):
        with self._lock:
            item.received += n
            self.done_bytes += n
        if self.on_bytes:
            self.on_bytes(n)

    def _fresh(self):
        if self._cancel.is_set():
            raise Cancelled()
        cli = self.make_client()
        with self._lock:
            self._active.add(cli)
        try:
            cli.connect()
            cli.login()
        except Exception:
            self._drop(cli)
            raise
        return cli

    def _drop(self, cli):
        if cli is None:
            return
        cli.close()
        with self._lock:
            self._active.discard(cli)

    def _worker(self, work: queue.Queue, conv: queue.Queue):
        try:
            cli = self._fresh()
        except Exception as e:
            with self._lock:
                self.refused.append(str(e))
            return
        with self._lock:
            self.live += 1
            self.max_live = max(self.max_live, self.live)
        try:
            while not self._cancel.is_set():
                try:
                    item = work.get_nowait()
                except queue.Empty:
                    return
                self._set(item, "downloading")
                ok = False
                for attempt in range(1, self.retries + 2):
                    try:
                        if cli is None:
                            cli = self._fresh()
                        cli.download(item.finfo, item.raw, progress=lambda n, it=item: self._add(it, n),
                                     start=item.finfo.get("_start"), end=item.finfo.get("_end"))
                        ok = True
                        break
                    except Exception as e:
                        self._drop(cli)
                        cli = None
                        if item.received:
                            self._add(item, -item.received)    # don't count a retried file twice
                        if self._cancel.is_set() or isinstance(e, Cancelled):
                            self._set(item, "cancelled")
                            return
                        if attempt > self.retries:
                            self._set(item, "failed", f"download failed ({e})")
                        else:
                            self._cancel.wait(2)
                if not ok:
                    continue
                if self.want_mp4:
                    self._set(item, "converting")
                    conv.put(item)
                else:
                    item.output = item.raw
                    self._set(item, "done")
        finally:
            self._drop(cli)
            with self._lock:
                self.live -= 1

    def _converter(self, conv: queue.Queue):
        while True:
            item = conv.get()
            if item is None:
                return
            if self._cancel.is_set():
                self._set(item, "cancelled")     # raw file kept; a re-run converts it
                continue
            try:
                convert_to_mp4(item.raw, item.base + ".mp4", audio=self.audio, quiet=True)
                if not self.keep_raw:
                    os.remove(item.raw)
                item.output = item.base + ".mp4"
                self._set(item, "done")
            except Exception as e:
                self._set(item, "failed", f"mp4 conversion failed ({e}); raw file kept")

    def run(self):
        """Blocking. Returns when every item is done, failed or cancelled."""
        self.t0 = time.time()
        work, conv = queue.Queue(), queue.Queue()
        n_dl = 0
        for it in self.items:
            if it.convert_only:
                self._set(it, "converting")
                conv.put(it)
            else:
                work.put(it)
                n_dl += 1
        conv_thread = None
        if self.want_mp4:
            conv_thread = threading.Thread(target=self._converter, args=(conv,), daemon=True)
            conv_thread.start()
        jobs = min(self.jobs, n_dl)
        if jobs:
            ths = [threading.Thread(target=self._worker, args=(work, conv), daemon=True)
                   for _ in range(jobs)]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
        self.t_dl_end = time.time()
        # Anything still queued: no connection could be opened, or we were cancelled.
        while True:
            try:
                it = work.get_nowait()
            except queue.Empty:
                break
            if self._cancel.is_set():
                self._set(it, "cancelled")
            else:
                self._set(it, "failed", "no connection to the NVR"
                          + (f" ({self.refused[0]})" if self.refused else ""))
        if conv_thread:
            conv.put(None)
            conv_thread.join()
        return self

    @property
    def elapsed(self) -> float:
        return time.time() - self.t0 if self.t0 else 0.0

    @property
    def download_elapsed(self) -> float:
        if not self.t0:
            return 0.0
        return (self.t_dl_end or time.time()) - self.t0


def cmd_download(args):
    os.makedirs(args.out, exist_ok=True)
    with make_client(args) as c:
        files = collect(args, c)
    if not files:
        print("No recordings found for that range.")
        return
    want_mp4 = not args.raw_only
    if want_mp4 and not find_ffmpeg():
        print("ffmpeg not found on PATH -> keeping raw .h264 files only.")
        want_mp4 = False

    todo, present = plan_downloads(files, args.out, window=(args.begin, args.end), want_mp4=want_mp4,
                                   trim_below=0 if args.no_trim else args.trim_below,
                                   overwrite=args.overwrite)
    n_dl = sum(1 for i in todo if not i.convert_only)
    n_conv = len(todo) - n_dl
    trimmed = sum(1 for i in todo if i.trimmed)
    dl = Downloader(lambda: make_client(args), todo, jobs=args.jobs, retries=args.retries,
                    want_mp4=want_mp4, keep_raw=args.keep_raw, audio=not args.no_audio)
    print(f"{len(files)} recordings found, {n_dl} to download (~{human(dl.total_bytes)})"
          + (f", {n_conv} already downloaded, to convert" if n_conv else "")
          + (f", {trimmed} trimmed to the requested window" if trimmed else "")
          + (f", {present} already present" if present else "")
          + f", up to {min(args.jobs, n_dl)} parallel connection(s)")
    if not todo:
        return
    prog = Progress(dl.total_bytes, len(todo))

    def on_item(item):
        if item.status == "done":
            with prog.lock:
                prog.done_files += 1

    dl.on_bytes, dl.on_item = prog.add, on_item
    dl.run()
    prog.draw(final=True)
    jobs = max(1, min(args.jobs, n_dl))
    if n_dl and not dl.max_live:
        print("  could not open any connection: " + (dl.refused[0] if dl.refused else "?"))
    elif dl.refused:
        print(f"  note: NVR accepted {dl.max_live} of {jobs} connections (others in use?)")
    el = dl.elapsed
    print(f"Done in {el:.0f}s, average {human(dl.done_bytes / max(el, 1e-6))}/s -> {os.path.abspath(args.out)}")
    for e in dl.errors:
        print("  ERROR:", e)
    if dl.errors:
        sys.exit(1)


def cmd_convert(args):
    for src in args.files:
        dst = os.path.splitext(src)[0] + ".mp4"
        print(f"{src} -> {dst}")
        convert_to_mp4(src, dst, audio=not args.no_audio, keep_temp=args.keep_temp)


def cmd_bench(args):
    """Measure how download throughput scales with parallel connections, and whether
    the NVR honours a sub-range of a file."""
    with make_client(args) as c:
        files = collect(args, c)
    files = [f for f in files if file_size_bytes(f) > 20 * 1024 * 1024]
    if not files:
        print("No recordings (>20 MB) in the given range; pass --from/--to covering some footage.")
        return
    levels = [int(x) for x in args.levels.split(",")]
    print(f"{len(files)} candidate files. Each round runs {args.seconds}s.\n")
    print(f"{'conns':>5} {'total MB/s':>11} {'per conn':>9} {'chunk B (median)':>17} {'gap ms (median)':>16}")

    for k in levels:
        if k > len(files):
            print(f"{k:>5}  (not enough files)")
            continue
        stats = [[] for _ in range(k)]
        totals = [0] * k
        errs = []

        def run(i):
            cli = make_client(args)
            try:
                cli.connect()
                cli.login()
                totals[i] = cli.download(files[i], None, max_seconds=args.seconds,
                                         on_chunk=lambda n, t: stats[i].append((n, t)))
            except Exception as e:
                errs.append(f"conn {i + 1}: {e}")
            finally:
                cli.close()

        t0 = time.time()
        ths = [threading.Thread(target=run, args=(i,)) for i in range(k)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        el = time.time() - t0
        sizes = sorted(n for s in stats for n, _ in s)
        gaps = sorted((b[1] - a[1]) * 1000 for s in stats for a, b in zip(s, s[1:]))
        med = lambda xs: xs[len(xs) // 2] if xs else 0
        tot = sum(totals) / max(el, 1e-6) / 1048576
        print(f"{k:>5} {tot:>11.2f} {tot / k:>9.2f} {med(sizes):>17} {med(gaps):>16.1f}"
              + (f"   errors: {'; '.join(errs)}" if errs else ""))
        if errs and not any(totals):
            break
        time.sleep(1)

    # Sub-range test: ask for 60 s from the middle of a file.
    f = files[0]
    b = dt.datetime.strptime(f["BeginTime"], "%Y-%m-%d %H:%M:%S")
    e = dt.datetime.strptime(f["EndTime"], "%Y-%m-%d %H:%M:%S")
    rs = b + (e - b) / 2
    re_ = rs + dt.timedelta(seconds=60)
    fmt = "%Y-%m-%d %H:%M:%S"
    print(f"\nSub-range test on ch{f['_channel'] + 1} {f['BeginTime']}..{f['EndTime']} "
          f"({human(file_size_bytes(f))}), asking for {rs:%H:%M:%S}-{re_:%H:%M:%S}")
    tmpd = tempfile.mkdtemp(prefix="xmdl_bench_")
    try:
        raw = os.path.join(tmpd, "range.h264")
        cli = make_client(args)
        cli.connect()
        cli.login()
        t0 = time.time()
        n = cli.download(f, raw, start=rs.strftime(fmt), end=re_.strftime(fmt), max_seconds=120)
        el = time.time() - t0
        cli.close()
        info = demux_xm(raw, os.path.join(tmpd, "v"), os.path.join(tmpd, "a"))
        keys = info["ikeys"]
        span = f"{keys[0][1]:%H:%M:%S} .. {keys[-1][1]:%H:%M:%S}" if keys else "no timestamps"
        print(f"  got {human(n)} in {el:.1f}s, footage {span}")
        slack = dt.timedelta(seconds=20)
        if keys and keys[0][1] >= rs - slack and keys[-1][1] <= re_ + slack:
            print("  -> the NVR honours sub-ranges: clips can be fetched without the whole file")
        elif keys and keys[0][1] < rs - slack:
            print("  -> sub-range ignored: footage starts at the beginning of the file")
        else:
            print("  -> inconclusive (no timestamps, or footage runs past the requested end)")
    except Exception as ex:
        print(f"  sub-range test failed: {ex}")
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def cmd_key(args):
    with make_client(args) as c:
        for k in args.keys:
            c.press_key(k)
            print(f"pressed {k}")
            time.sleep(args.delay)


def cmd_synctime(args):
    with make_client(args) as c:
        before = c.get_time()
        now = dt.datetime.now()
        c.set_time(now)
        print(f"NVR clock was {before}, set to {now:%Y-%m-%d %H:%M:%S}")


def cmd_set(args, key_path, label):
    section, key = key_path
    val = args.state == "on"
    with make_client(args) as c:
        old = c.set_config_key(section, key, val)
        restart = getattr(c, "restart_needed", False)
    if old == val:
        print(f"{label} already {args.state}.")
    else:
        print(f"{label}: {old} -> {val}"
              + ("  (saved; takes effect after the NVR reboots)" if restart else ""))


def main():
    p = argparse.ArgumentParser(description="Download recordings from a Xiongmai/XMEye NVR over the LAN.")
    p.add_argument("--host", default=DEFAULT_HOST, help="NVR IP address (or set XM_HOST)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="DVRIP TCP port (default 34567)")
    p.add_argument("--user", default=os.environ.get("XM_USER", "admin"))
    p.add_argument("--password", default=None, help="or set XM_PASS; prompted if neither given")
    p.add_argument("-v", "--verbose", action="store_true", help="dump protocol traffic to stderr")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="show device info, clock, cloud and high-speed-download state")

    def add_range(sp):
        today = dt.date.today().strftime("%Y-%m-%d")
        sp.add_argument("--from", dest="begin", type=parse_time, default=parse_time(today),
                        help="start, e.g. '2026-11-28 18:00' (default: today 00:00)")
        sp.add_argument("--to", dest="end", type=lambda s: parse_time(s, end=True),
                        default=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        help="end (default: now; a bare date means end of that day)")
        sp.add_argument("--channels", help="comma-separated, 1-based, e.g. 1,3 (default: all)")
        sp.add_argument("--event", default="*", help="* all, R regular, M motion, A alarm, H manual")

    sp = sub.add_parser("list", help="list recordings in a time range")
    add_range(sp)

    sp = sub.add_parser("download", help="download recordings in a time range")
    add_range(sp)
    sp.add_argument("--out", default="recordings", help="output folder (default ./recordings)")
    sp.add_argument("--jobs", type=int, default=8,
                    help="parallel connections (default 8; NVR is paced ~1 MB/s per connection, max ~10 total)")
    sp.add_argument("--no-trim", action="store_true",
                    help="download whole files even if only part of one is inside --from/--to")
    sp.add_argument("--trim-below", type=float, default=0.35,
                    help="only trim when the wanted part is less than this fraction of the file (default 0.35)")
    sp.add_argument("--retries", type=int, default=2)
    sp.add_argument("--raw-only", action="store_true", help="keep the NVR's .h264 files, skip mp4")
    sp.add_argument("--keep-raw", action="store_true", help="keep .h264 next to the .mp4")
    sp.add_argument("--no-audio", action="store_true")
    sp.add_argument("--overwrite", action="store_true", help="re-download files that already exist")

    sp = sub.add_parser("convert", help="convert NVR .h264 files (from USB export or download) to .mp4")
    sp.add_argument("files", nargs="+")
    sp.add_argument("--no-audio", action="store_true")
    sp.add_argument("--keep-temp", action="store_true")

    sp = sub.add_parser("bench", help="measure throughput vs number of parallel connections")
    add_range(sp)
    sp.add_argument("--levels", default="1,2,4,6,8", help="connection counts to try (default 1,2,4,6,8)")
    sp.add_argument("--seconds", type=int, default=15, help="duration of each round (default 15)")

    sp = sub.add_parser("key", help="press keys on the NVR's local GUI, e.g. 'key Menu' or 'key Esc Esc SPLIT4'")
    sp.add_argument("keys", nargs="+")
    sp.add_argument("--delay", type=float, default=0.4, help="seconds between keys (default 0.4)")

    sub.add_parser("synctime", help="set the NVR clock from this PC (needed once NTP is blocked)")

    sp = sub.add_parser("hsdownload", help="toggle the NVR's 'High Speed Download' setting")
    sp.add_argument("state", choices=["on", "off"])
    sp = sub.add_parser("cloud", help="toggle the XMEye cloud relay (NetWork.Nat.NatEnable)")
    sp.add_argument("state", choices=["on", "off"])

    args = p.parse_args()
    if args.cmd != "convert":
        if not args.host:
            p.error("no NVR address: pass --host <ip> or set the XM_HOST environment variable")
        args.password = get_password(args)
    try:
        if args.cmd == "info":
            cmd_info(args)
        elif args.cmd == "list":
            cmd_list(args)
        elif args.cmd == "download":
            cmd_download(args)
        elif args.cmd == "convert":
            cmd_convert(args)
        elif args.cmd == "bench":
            cmd_bench(args)
        elif args.cmd == "key":
            cmd_key(args)
        elif args.cmd == "synctime":
            cmd_synctime(args)
        elif args.cmd == "hsdownload":
            cmd_set(args, ("NetWork.NetCommon", "UseHSDownLoad"), "High speed download")
        elif args.cmd == "cloud":
            cmd_set(args, ("NetWork.Nat", "NatEnable"), "Cloud relay")
    except (DVRIPError, OSError) as e:
        print(f"\nError: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
