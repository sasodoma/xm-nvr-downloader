#!/usr/bin/env python3
"""
Build a SAMPLE.h264 in the NVR's frame format from an ordinary MP4, for mock_nvr.py.

    python make_sample.py any_clip.mp4 SAMPLE.h264 --seconds 75

Extracts H.264/H.265 video (Annex-B) and A-law audio with ffmpeg, splits the video into
access units and wraps each in the NVR's frame headers (FC I-frame / FD P-frame / FA audio),
with I-frame timestamps starting at 2026-11-28 12:00:00. A raw download from the real NVR
(`xmdl.py download --raw-only`) is the more faithful sample; this is for when none is at hand.
"""
import argparse
import datetime as dt
import os
import shutil
import struct
import subprocess
import tempfile


def pack_dt(t: dt.datetime) -> int:
    return ((t.year - 2000) << 26) | (t.month << 22) | (t.day << 17) | (t.hour << 12) | (t.minute << 6) | t.second


def nal_units(es: bytes):
    """Yield (start, end) of each NAL unit payload (after its start code)."""
    starts = []
    i = es.find(b"\x00\x00\x01")
    while i != -1:
        starts.append(i + 3)
        i = es.find(b"\x00\x00\x01", i + 3)
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else len(es)
        if e > s and es[e - 1] == 0:          # 4-byte start code of the next unit
            e -= 1
        yield s, e


def access_units(es: bytes, hevc: bool):
    """Group NAL units into frames. Returns list of (bytes_annexb, is_key)."""
    aus, cur, cur_has_vcl, cur_key = [], [], False, False

    def flush():
        nonlocal cur, cur_has_vcl, cur_key
        if cur:
            aus.append((b"".join(b"\x00\x00\x00\x01" + es[s:e] for s, e in cur), cur_key))
        cur, cur_has_vcl, cur_key = [], False, False

    for s, e in nal_units(es):
        if e - s < 2:
            continue
        if hevc:
            t = (es[s] >> 1) & 0x3F
            vcl = t < 32
            first_slice = vcl and bool(es[s + 2] & 0x80)
            key = 16 <= t <= 23
            prefix = t in (32, 33, 34, 35, 39)
        else:
            t = es[s] & 0x1F
            vcl = 1 <= t <= 5
            first_slice = vcl and bool(es[s + 1] & 0x80)   # first_mb_in_slice == 0
            key = t == 5
            prefix = t in (6, 7, 8, 9)
        if cur_has_vcl and (prefix or first_slice):
            flush()
        cur.append((s, e))
        cur_has_vcl |= vcl
        cur_key |= key
    flush()
    return aus


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--seconds", type=float, default=75)
    ap.add_argument("--start", default="2026-11-28 12:00:00")
    a = ap.parse_args()

    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name,width,height,avg_frame_rate", "-of", "default=nw=1", a.src],
                           capture_output=True, text=True, check=True).stdout
    p = dict(line.split("=", 1) for line in probe.split())
    codec = p["codec_name"]
    num, den = (int(x) for x in p["avg_frame_rate"].split("/"))
    fps = num / den
    w, h = int(p["width"]), int(p["height"])
    hevc = codec == "hevc"

    tmp = tempfile.mkdtemp(prefix="xmsample_")
    try:
        ves, aes = os.path.join(tmp, "v.es"), os.path.join(tmp, "a.alaw")
        bsf = "hevc_mp4toannexb" if hevc else "h264_mp4toannexb"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", str(a.seconds), "-i", a.src,
                        "-map", "0:v:0", "-c:v", "copy", "-bsf:v", bsf, "-f", codec, ves,
                        "-map", "0:a:0?", "-c:a", "pcm_alaw", "-ar", "8000", "-ac", "1", "-f", "alaw", aes],
                       check=True)
        es = open(ves, "rb").read()
        audio = open(aes, "rb").read() if os.path.exists(aes) else b""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    aus = access_units(es, hevc)
    t0 = dt.datetime.strptime(a.start, "%Y-%m-%d %H:%M:%S")
    media = 3 if hevc else 2
    out = bytearray()
    apos, achunk = 0, 320                      # 40 ms of 8 kHz A-law per audio frame
    for n, (au, key) in enumerate(aus):
        t = n / fps
        while apos < len(audio) and apos / 8000 <= t:
            blk = audio[apos:apos + achunk]
            out += b"\x00\x00\x01\xFA" + struct.pack("<BBH", 0x0E, 0x02, len(blk)) + blk
            apos += len(blk)
        if key:
            stamp = pack_dt(t0 + dt.timedelta(seconds=int(t)))
            out += b"\x00\x00\x01\xFC" + struct.pack("<BBBBII", media, round(fps), (w // 8) & 0xFF, (h // 8) & 0xFF, stamp, len(au)) + au
        else:
            out += b"\x00\x00\x01\xFD" + struct.pack("<I", len(au)) + au
    with open(a.dst, "wb") as fh:
        fh.write(out)
    keys = sum(1 for _, k in aus if k)
    print(f"{a.dst}: {codec} {w}x{h} {len(aus)} frames ({keys} key) @ {fps:.2f} fps, "
          f"audio {len(audio) / 8000:.0f}s, {len(out) / 1048576:.1f} MB")


if __name__ == "__main__":
    main()
